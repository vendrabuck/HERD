"""A refused restore or topology save names a blocking reservation only to a reader who
may see it (issue #2153, CFG-VER-12, TOPO-VER-5, TOPO-EDIT-4).

Against a running stack: the session's non-admin user sees one device, through a device
group, and holds a `manage` grant on it. The admin books that device alone, and books it
again, in a later window, together with a second device the user may not see. The user
restores an older configuration of the device, restores an older version of their own
topology that both bookings reference, and saves a changed canvas over it. Each refusal
names the first booking by its purpose and owner and describes the second by its status
only; the user's own calendar shows the first and not the second. Once the second device
is shown to them too, both are named, and the admin reads both by name throughout.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY

import pytest

from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio


async def _book(admin_client, devices: list[str], purpose: str, topology_id: str, day: int) -> dict:
    start = datetime.now(timezone.utc) + timedelta(days=day)
    resp = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": devices,
            "purpose": purpose,
            "topology_id": topology_id,
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _calendar_ids(client) -> set[str]:
    now = datetime.now(timezone.utc)
    resp = await client.get(
        "/reservations/calendar",
        params={
            "range_start": now.isoformat(),
            "range_end": (now + timedelta(days=5)).isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    return {r["id"] for r in resp.json()}


async def test_a_refusal_names_only_the_bookings_the_reader_may_see(
    admin_client, user_client, visible_fresh_device, fresh_devices
):
    suffix = uuid.uuid4().hex[:8]
    shown = visible_fresh_device["id"]
    (other,) = await fresh_devices(1)
    seen_purpose, hidden_purpose = f"int-seen-{suffix}", f"int-hidden-{suffix}"
    bookings: list[dict] = []
    made: list[str] = []
    topology_id = None
    try:
        # The user's manage grant on the device they see, and an older configuration.
        me = (await user_client.get("/auth/me")).json()
        resp = await admin_client.post("/auth/groups", json={"name": f"int-2153-ug-{suffix}"})
        assert resp.status_code == 201, resp.text
        group = resp.json()["id"]
        made.append(f"/auth/groups/{group}")
        resp = await admin_client.post(
            f"/auth/groups/{group}/members/bulk", json={"user_ids": [me["id"]]}
        )
        assert resp.status_code == 200, resp.text
        resp = await admin_client.post(
            "/acl/grants",
            json={
                "group_id": group,
                "resource_type": "device",
                "resource_id": shown,
                "permission": "manage",
            },
        )
        assert resp.status_code == 201, resp.text
        made.append(f"/acl/grants/{resp.json()['id']}")
        configs = f"/inventory/devices/{shown}/config-versions"
        resp = await admin_client.post(configs, json={"config": {"vlan": 7}})
        assert resp.status_code == 201, resp.text
        config_restore = f"{configs}/{resp.json()['id']}/restore"

        # The user's own topology, with one stored version.
        resp = await user_client.post("/cabling/topologies", json={"name": f"int-2153-{suffix}"})
        assert resp.status_code == 201, resp.text
        topology_id = resp.json()["id"]
        topology = f"/cabling/topologies/{topology_id}"
        resp = await user_client.put(
            topology, json={"canvas_data": {"nodes": [{"id": "n1"}], "edges": []}}
        )
        assert resp.status_code == 200, resp.text
        (version,) = (await user_client.get(f"{topology}/versions")).json()["items"]
        topology_restore = f"{topology}/versions/{version['id']}/restore"

        seen = await _book(admin_client, [shown], seen_purpose, topology_id, day=1)
        bookings.append(seen)
        hidden = await _book(admin_client, [shown, other["id"]], hidden_purpose, topology_id, day=2)
        bookings.append(hidden)

        async def refused(client, restore: str) -> list[dict]:
            """The whole answer is the message and these entries, here in a fixed order."""
            if restore == topology:
                changed = {"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []}
                resp = await client.put(
                    topology, json={"canvas_data": changed, "expected_revision": revision}
                )
            else:
                resp = await client.post(restore, json={})
            assert resp.status_code == 409, resp.text
            (detail,) = resp.json().values()
            assert set(detail) == {"message", "reservations"}, resp.text
            return sorted(detail["reservations"], key=lambda r: r.get("purpose", "~"))

        def named(booking: dict) -> dict:
            return {
                "id": booking["id"],
                "status": booking["status"],
                "end_time": ANY,
                "purpose": booking["purpose"],
                "owner_name": booking["owner_name"],
            }

        calendar = await _calendar_ids(user_client)
        assert seen["id"] in calendar and hidden["id"] not in calendar
        both = [named(hidden), named(seen)]
        revision = (await user_client.get(topology)).json()["revision"]
        for restore in (config_restore, topology_restore, topology):
            assert await refused(user_client, restore) == [
                named(seen),
                {"status": hidden["status"]},
            ]
        # The admin's own bookings do not block their configuration restore (CFG-VER-12).
        assert await refused(admin_client, topology_restore) == both

        # The same reader, once they may see the second device.
        resp = await admin_client.post(
            "/inventory/device-groups", json={"name": f"int-2153-dg-{suffix}"}
        )
        assert resp.status_code == 201, resp.text
        device_group = f"/inventory/device-groups/{resp.json()['id']}"
        made.append(device_group)
        for path, body in (
            ("devices/bulk", {"device_ids": [other["id"]]}),
            ("permissions/bulk", {"user_group_ids": [group]}),
        ):
            resp = await admin_client.post(f"{device_group}/{path}", json=body)
            assert resp.status_code in (200, 201), resp.text
        assert hidden["id"] in await _calendar_ids(user_client)
        for restore in (config_restore, topology_restore, topology):
            assert await refused(user_client, restore) == both
    finally:
        for booking in bookings:
            await admin_client.delete(f"/reservations/{booking['id']}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for path in reversed(made):
            await admin_client.delete(path)
