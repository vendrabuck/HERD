"""Integration test for inventory's `POST /devices/status/batch` (issue #1351).

Through the gateway against the running stack:

- the route takes the internal token and nothing else: an admin's bearer token
  without it, or with a wrong one, is refused and writes nothing (INV-STATUS-12);
- with the internal token (read from the repo .env, loaded by conftest, as
  test_reservation_fork_flow.py does) a batch sets every listed device, and a
  batch naming an id no device has is refused whole with the ids named
  (INV-STATUS-10, INV-STATUS-11);
- a batch with `only_from` leaves a device an admin set otherwise as it is
  (INV-STATUS-14);
- a batch whose `write_number` is below one the device has had changes nothing
  (INV-STATUS-15);
- a booking of several exclusive devices ends with every device RESERVED, and its
  release with every device AVAILABLE (RES-HOLD-10).
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

INTERNAL_TOKEN = os.getenv("INTERNAL_API_TOKEN", "")
URL = "/inventory/devices/status/batch"


async def _statuses(client, devices) -> list[str]:
    out = []
    for device in devices:
        resp = await client.get(f"/inventory/devices/{device['id']}")
        assert resp.status_code == 200
        out.append(resp.json()["status"])
    return out


def _body(devices, status="RESERVED") -> dict:
    return {"device_ids": [d["id"] for d in devices], "status": status}


@pytest.mark.parametrize(
    ("headers", "code"),
    [({}, 422), ({"X-Internal-Token": "not-the-token"}, 403)],
    ids=["bearer-only", "wrong-token"],
)
async def test_an_admin_without_the_internal_token_writes_nothing(
    admin_client, fresh_devices, headers, code
):
    devices = await fresh_devices(2)
    resp = await admin_client.post(URL, json=_body(devices), headers=headers)
    assert resp.status_code == code, resp.text
    assert await _statuses(admin_client, devices) == ["AVAILABLE", "AVAILABLE"]


async def test_the_internal_token_sets_the_whole_batch_or_nothing(admin_client, fresh_devices):
    if not INTERNAL_TOKEN:
        pytest.skip("INTERNAL_API_TOKEN not available; cannot drive the internal route")
    headers = {"X-Internal-Token": INTERNAL_TOKEN}
    devices = await fresh_devices(3)
    unknown = str(uuid.uuid4())
    refused = await admin_client.post(
        URL,
        json={"device_ids": [d["id"] for d in devices] + [unknown], "status": "MAINTENANCE"},
        headers=headers,
    )
    assert refused.status_code == 404, refused.text
    assert refused.json() == {"detail": {"error": "devices_not_found", "device_ids": [unknown]}}
    assert await _statuses(admin_client, devices) == ["AVAILABLE"] * 3

    applied = await admin_client.post(URL, json=_body(devices, "MAINTENANCE"), headers=headers)
    assert applied.status_code == 200, applied.text
    assert await _statuses(admin_client, devices) == ["MAINTENANCE"] * 3
    restored = await admin_client.post(URL, json=_body(devices, "AVAILABLE"), headers=headers)
    assert restored.status_code == 200, restored.text


async def test_only_from_leaves_an_admins_status_alone(admin_client, fresh_devices):
    if not INTERNAL_TOKEN:
        pytest.skip("INTERNAL_API_TOKEN not available; cannot drive the internal route")
    headers = {"X-Internal-Token": INTERNAL_TOKEN}
    held, set_by_admin = devices = await fresh_devices(2)
    assert (await admin_client.post(URL, json=_body(devices), headers=headers)).is_success
    put = await admin_client.put(
        f"/inventory/devices/{set_by_admin['id']}", json={"status": "MAINTENANCE"}
    )
    assert put.status_code == 200, put.text
    body = _body(devices, "AVAILABLE") | {"only_from": "RESERVED"}
    resp = await admin_client.post(URL, json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_ids"] == [held["id"]]
    assert await _statuses(admin_client, devices) == ["AVAILABLE", "MAINTENANCE"]


async def test_a_write_that_arrives_after_a_newer_one_changes_nothing(admin_client, fresh_devices):
    """A release with number 8, then the RESERVED with number 7 that was sent before it."""
    if not INTERNAL_TOKEN:
        pytest.skip("INTERNAL_API_TOKEN not available; cannot drive the internal route")
    headers = {"X-Internal-Token": INTERNAL_TOKEN}
    device, other = await fresh_devices(2)
    release = _body([device], "AVAILABLE") | {"only_from": "RESERVED", "write_number": 8}
    newer = await admin_client.post(URL, json=release, headers=headers)
    assert (newer.status_code, newer.json()["newer_number"]) == (200, None), newer.text
    late = await admin_client.post(
        URL, json=_body([device, other]) | {"write_number": 7}, headers=headers
    )
    assert late.status_code == 200, late.text
    assert late.json() == {
        "status": "RESERVED",
        "device_ids": [other["id"]],
        "write_number": 7,
        "newer_number": 8,
    }
    assert await _statuses(admin_client, [device, other]) == ["AVAILABLE", "RESERVED"]


async def test_a_booking_holds_and_releases_every_device(admin_client, fresh_devices):
    devices = await fresh_devices(4)
    purpose = f"int-status-batch-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    created = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": [d["id"] for d in devices],
            "purpose": purpose,
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
        timeout=30.0,
    )
    assert created.status_code == 201, created.text
    reservation_id = created.json()["id"]
    try:
        assert created.json()["status"] == "ACTIVE"
        assert await _statuses(admin_client, devices) == ["RESERVED"] * 4
        released = await admin_client.put(f"/reservations/{reservation_id}/release")
        assert released.status_code == 200, released.text
        assert await _statuses(admin_client, devices) == ["AVAILABLE"] * 4
    finally:
        # A release that already ran makes this a no-op; a regression that left the
        # row live must not leave devices the teardown cannot delete.
        await admin_client.delete(f"/reservations/{reservation_id}")
