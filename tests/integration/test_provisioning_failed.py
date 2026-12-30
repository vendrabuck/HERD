"""Integration test for the provisioning FAILED branch: no device left RESERVED.

Issue #214 headline cross-cutting gap: when marking exclusive devices RESERVED
in inventory fails after retries on `POST /reservations`, the reservation must
land FAILED, the request must return 503, and no device may be left RESERVED.

This exercises that path live by driving inventory's double-gated fault-injection
seam (services/inventory/app/routers/devices.py): with HERD_FAULT_INJECTION set
(docker-compose.override.yml, dev/test only) a status batch that holds a device
whose name carries the __herd_fault_status__ sentinel is refused whole with a 503.
Since issue #1351 the create sends both exclusive devices in ONE all-or-nothing
`POST /devices/status/batch`, every attempt is refused, retries exhaust, and the
row lands FAILED.

The sweep writes one device a call (RES-HOLD-13), so a tick that falls into the create's
attempts sets the normal device RESERVED for the row that still has it (RES-HOLD-15), and a
later tick releases it. So the test waits for that release and reads no status before it.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._device_teardown import delete_devices_checked
from .test_owed_release_live import _owed, _status, _until

pytestmark = pytest.mark.asyncio

# Mirrors services/inventory/app/routers/devices.py:_FAULT_STATUS_SENTINEL.
_FAULT_STATUS_SENTINEL = "__herd_fault_status__"


async def _create_named_device(client, template_id: str, name: str) -> dict:
    """Create a fresh AVAILABLE device with an explicit name (the seam keys off it)."""
    body = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {"model": "test"},
    }
    resp = await client.post("/inventory/devices", json=body)
    resp.raise_for_status()
    return resp.json()


@pytest.mark.timeout(240)
async def test_provisioning_failure_lands_failed_and_leaves_no_device_reserved(
    admin_client, dut_template
):
    """Retry-exhaustion to FAILED, 503 to caller, and both devices AVAILABLE.

    Device X carries the fault sentinel, so every status batch holding it is refused;
    device Y is normal. The create sends X and Y in one batch, so none of its attempts
    reserves either. The FAILED transition owes the release of both (RES-HOLD-12), and its
    one try is a batch holding X too, so it is refused as well. The sweep then tries each
    device by itself: Y's release is made and settled, and X's stays owed.
    """
    suffix = uuid.uuid4().hex[:8]
    purpose = f"int-provision-fail-{suffix}"

    # Device X: name carries the sentinel, so its status update will be refused.
    device_x = await _create_named_device(
        admin_client,
        dut_template["id"],
        f"int-{_FAULT_STATUS_SENTINEL}-{suffix}",
    )
    # Device Y: normal name; it shares X's batches in the create, never in the sweep.
    device_y = await _create_named_device(
        admin_client,
        dut_template["id"],
        f"int-normal-{suffix}",
    )

    try:
        now = datetime.now(timezone.utc)
        body = {
            "device_ids": [device_x["id"], device_y["id"]],
            "purpose": purpose,
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        }
        # Both devices are exclusive (template default) and AVAILABLE, so the create
        # reaches the inventory-flip step, where X's update keeps failing. Allow for
        # the ~1.5s of retry backoff (3 attempts, 0.5s + 1.0s) plus request overhead.
        create_resp = await admin_client.post("/reservations/", json=body, timeout=30.0)

        # 1. Provisioning failed after retries: the router maps the RuntimeError to 503.
        assert create_resp.status_code == 503, create_resp.text

        # 2. The reservation row persists as FAILED. Find it among the caller's
        #    reservations by the unique purpose string (most recent if duplicated).
        list_resp = await admin_client.get("/reservations/", params={"limit": 500})
        assert list_resp.status_code == 200
        items = list_resp.json()["items"]
        mine = [r for r in items if r.get("purpose") == purpose]
        assert mine, f"no reservation found with purpose {purpose!r}"
        mine.sort(key=lambda r: r["created_at"], reverse=True)
        reservation = mine[0]
        assert reservation["status"] == "FAILED", reservation
        assert set(reservation["device_ids"]) == {device_x["id"], device_y["id"]}

        # 3. The release is owed until the sweep has made it, within one tick as a rule.
        async def only_x_is_owed():
            return _owed(reservation["id"]) == {device_x["id"]}

        await _until("the release of the normal device settled", 150, only_x_is_owed)
        assert await _status(admin_client, device_y["id"]) == "AVAILABLE"
        # Inventory refuses every write of X, so nothing ever reserved it.
        assert await _status(admin_client, device_x["id"]) == "AVAILABLE"
    finally:
        # Cancel whatever this booking left live before the devices go. If the path
        # under test regresses (the row ends ACTIVE, not FAILED), the assertion above
        # is the failure to read, not a device_in_use refusal from the teardown. A
        # cancel on the FAILED row a correct stack leaves is a no-op.
        leftovers = await admin_client.get(
            "/reservations/", params={"search": purpose, "limit": 50}
        )
        if leftovers.status_code == 200:
            for row in leftovers.json()["items"]:
                if row.get("purpose") == purpose:
                    await admin_client.delete(f"/reservations/{row['id']}")
        await delete_devices_checked(admin_client, [device_x["id"], device_y["id"]])
