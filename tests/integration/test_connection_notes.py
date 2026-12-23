"""Who reads a connection's `notes`, through the gateway (TOPO-CONN-9).

An admin records a cable with notes between a device the session's regular user sees and
one they do not. The list and the single read answer that user the cable with `notes`
null and every other field as the admin reads it; the user's own writes are refused; and
the admin then reads the notes as they were recorded.

Self-seeding: `visible_fresh_device` shows its device to the regular user and
`fresh_devices` makes the other end; a device group granted to nobody holds both, so
cabling's group boundary lets them be joined. The cable is deleted in a finally, before the
devices' own teardown.
"""

import uuid

import pytest

pytestmark = pytest.mark.asyncio

NOTES = "Rack 4, panel 2, ports 7 and 8"


async def _reads(client, connection_id: str, device_id: str) -> list[dict]:
    """The cable as the list and then the single read answer it to this client."""
    listed = await client.get("/cabling/connections", params={"device_id": device_id})
    assert listed.status_code == 200, listed.text
    (item,) = [c for c in listed.json()["items"] if c["id"] == connection_id]
    single = await client.get(f"/cabling/connections/{connection_id}")
    assert single.status_code == 200, single.text
    return [item, single.json()]


async def test_a_regular_user_reads_a_cable_with_null_notes_and_an_admin_reads_them(
    admin_client, user_client, visible_fresh_device, fresh_devices
):
    seen = visible_fresh_device
    (unseen,) = await fresh_devices(1)
    # The two ends must share a device group to be cabled; this one is granted to nobody.
    group = await admin_client.post(
        "/inventory/device-groups", json={"name": f"int-notes-dg-{uuid.uuid4().hex[:8]}"}
    )
    assert group.status_code == 201, group.text
    group_url = f"/inventory/device-groups/{group.json()['id']}"
    cable = None
    body = {
        "device_a_id": seen["id"],
        "port_a": "eth0",
        "device_b_id": unseen["id"],
        "port_b": "eth0",
        "notes": NOTES,
    }
    try:
        shared = await admin_client.post(
            f"{group_url}/devices/bulk", json={"device_ids": [seen["id"], unseen["id"]]}
        )
        assert shared.status_code == 200, shared.text
        created = await admin_client.post("/cabling/connections", json=body)
        assert created.status_code == 201, created.text
        cable = created.json()["id"]
        assert created.json()["notes"] == NOTES
        admins = await _reads(admin_client, cable, seen["id"])
        assert [answer["notes"] for answer in admins] == [NOTES, NOTES]

        users = await _reads(user_client, cable, seen["id"])
        assert (users[0]["device_a_visible"], users[0]["device_b_visible"]) == (True, False)
        for mine, theirs in zip(users, admins, strict=True):
            assert "notes" in mine and mine["notes"] is None
            differs = {k for k in theirs if mine[k] != theirs[k]}
            assert differs <= {"notes", "device_b_visible"}

        # What the user read, sent back, changes nothing.
        url = f"/cabling/connections/{cable}"
        sharing = {"sharing": "exclusive", "connection_ids": [cable]}
        for sent in (users[1], sharing):
            assert (await user_client.patch(url, json=sent)).status_code == 403
        assert (await user_client.post("/cabling/connections", json=body)).status_code == 403
        admins = await _reads(admin_client, cable, seen["id"])
        assert [answer["notes"] for answer in admins] == [NOTES, NOTES]
    finally:
        if cable is not None:
            resp = await admin_client.delete(f"/cabling/connections/{cable}")
            assert resp.status_code in (204, 404), resp.text
        await admin_client.delete(group_url)
