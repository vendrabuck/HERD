"""Integration test: refusals that used to name a device by its id (issue #2152).

Against a running stack: a create naming a deleted device answers its id as data beside
the unchanged sentence, the same for an admin and, as a refusal that says nothing about
the device, for a user; a cable to a deleted device names the end, never the id; and an
AI commit whose device was deleted names it by its proposal role and leaves no topology
behind. The Grants page's four reads answer the names of existing resources and leave out
one that does not exist.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio


def _window() -> dict:
    start = datetime.now(timezone.utc) + timedelta(days=30)
    return {
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=1)).isoformat(),
    }


@pytest.fixture
async def deleted_device_id(admin_client, fresh_devices):
    """The id of a device that existed and was deleted (its fixture's own delete then
    finds nothing to do)."""
    device = (await fresh_devices(1))[0]
    await delete_device_checked(admin_client, device["id"])
    return device["id"]


async def test_a_create_naming_a_deleted_device_answers_its_id_beside_the_sentence(
    admin_client, fresh_device, deleted_device_id
):
    resp = await admin_client.post(
        "/reservations/",
        json={"device_ids": [fresh_device["id"], deleted_device_id], **_window()},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": f"Device {deleted_device_id} not found in inventory",
        "missing_device_ids": [deleted_device_id],
    }


async def test_a_user_is_not_told_whether_a_device_is_deleted_or_hidden(
    user_client, fresh_device, deleted_device_id
):
    """`fresh_device` exists and is in no group the user is in."""
    answers = []
    for device_id in (fresh_device["id"], deleted_device_id):
        resp = await user_client.post(
            "/reservations/", json={"device_ids": [device_id], **_window()}
        )
        answers.append((resp.status_code, resp.text.replace(device_id, "<id>")))
    assert answers[0] == answers[1]
    assert answers[0][0] in (403, 422)


async def test_a_cable_to_a_deleted_device_names_the_end_not_the_id(
    admin_client, fresh_device, deleted_device_id
):
    body = {
        "device_a_id": fresh_device["id"],
        "port_a": "eth0",
        "device_b_id": deleted_device_id,
        "port_b": "eth0",
        "connection_type": "L1",
    }
    resp = await admin_client.post("/cabling/connections", json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "Device B does not exist"}


async def test_an_ai_commit_of_a_deleted_device_names_its_role_and_leaves_no_topology(
    admin_client, deleted_device_id
):
    name = f"names-not-ids-{uuid.uuid4().hex[:8]}"
    resp = await admin_client.post(
        "/ai/commit",
        json={
            "topology_name": name,
            "devices": [{"role": "edge-fw", "device_id": deleted_device_id}],
            "edges": [],
            **_window(),
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "Failed to create reservation: edge-fw not found in inventory"}
    left = await admin_client.get("/cabling/topologies", params={"search": name})
    assert left.status_code == 200, left.text
    assert left.json()["total"] == 0


async def test_the_grants_pages_reads_name_what_exists_and_leave_out_what_does_not(
    admin_client, user_client, fresh_device
):
    """The page asks each of these once for a page of grants (IAM-ACL-16). A regular user
    is refused the reservations read and is answered no device they may not see, so the
    page's names come from the admin's own rights and nothing wider."""
    gone = str(uuid.uuid4())
    batch = {"device_ids": [fresh_device["id"], gone]}
    devices = await admin_client.post("/inventory/devices/batch", json=batch)
    assert devices.status_code == 200, devices.text
    assert [(d["id"], d["name"]) for d in devices.json()["items"]] == [
        (fresh_device["id"], fresh_device["name"])
    ]
    for path in ("/cabling/topologies", "/reservations/"):
        resp = await admin_client.get(path, params={"id": gone, "limit": 1, "all": "true"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["items"] == []
    secrets = await admin_client.get("/secrets/secrets")
    assert secrets.status_code == 200, secrets.text
    assert all("value" not in s for s in secrets.json())

    as_user = await user_client.post("/inventory/devices/batch", json=batch)
    assert as_user.status_code == 200, as_user.text
    assert as_user.json()["items"] == []
    refused = await user_client.get("/reservations/", params={"id": gone, "all": "true"})
    assert refused.status_code == 403, refused.text
