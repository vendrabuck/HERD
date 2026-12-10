"""Activity through HERD on a running stack (issue #1944, RES-ACTIVITY-1 to
RES-ACTIVITY-8, CFG-RUN-11).

- An execute through the API, naming the caller's reservation, reaches reservations
  through execution's outbox, HERD_EXECUTION, and the activity consumer: the
  reservation's `active_device_hours` becomes at least 1 within a bound.
- An early release ends the measured window at the release time.
- Another user reads 404 `Reservation not found`; an admin reads the figures.

That a health poll stages no event is pinned at unit level only (the reservations
spec's test coverage map names the tests). The scheduler polls only the devices of a
registry it refreshes every `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` (300 s by default)
and pushes a due device it does not know yet that far ahead, so a new device can wait
about that long for its first poll, far past any bound this suite can afford.

Teardown contract (docs/specs/TESTING.md): every reservation is cancelled or released
in a `finally` before its device fixture deletes the device.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

# The bound on the event's trip: relay tick 5 s plus the consumer's fetch wait 5 s,
# with room for a busy stack.
ACTIVITY_WAIT_SECONDS = 25
SCOPE = "activity through HERD; sessions opened directly on a device are not seen"


async def _book(client, device_id: str) -> dict:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": f"activity integration {uuid.uuid4().hex[:8]}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _activity(client, reservation_id: str) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}/activity")
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.timeout(60)
async def test_an_execute_counts_and_an_early_release_ends_the_window(admin_client, fresh_device):
    reservation = await _book(admin_client, fresh_device["id"])
    released = False
    try:
        before = await _activity(admin_client, reservation["id"])
        assert before["measured"] is True
        assert before["scope"] == SCOPE
        assert before["active_device_hours"] == 0
        run = await admin_client.post(
            "/execution/execute",
            json={
                "device_id": fresh_device["id"],
                "action": "status",
                "user_id": str(uuid.uuid4()),
                "reservation_id": reservation["id"],
            },
        )
        assert run.status_code == 201, run.text
        assert run.json()["initiator"] == "user"

        deadline = time.monotonic() + ACTIVITY_WAIT_SECONDS
        body = await _activity(admin_client, reservation["id"])
        while body["active_device_hours"] < 1 and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            body = await _activity(admin_client, reservation["id"])
        assert body["active_device_hours"] >= 1, body
        assert body["active_device_hours"] <= body["reserved_device_hours"]
        (device,) = body["devices"]
        assert device["device_id"] == fresh_device["id"]
        assert device["last_activity_at"] is not None

        release = await admin_client.put(f"/reservations/{reservation['id']}/release")
        assert release.status_code == 200, release.text
        released = True
        ended_at = datetime.fromisoformat(release.json()["ended_at"])
        after = await _activity(admin_client, reservation["id"])
        assert after["measured"] is True
        assert datetime.fromisoformat(after["window_end"]) == ended_at
        assert after["active_device_hours"] == body["active_device_hours"]
    finally:
        if not released:
            await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_another_user_reads_404_and_an_admin_reads_it(
    admin_client, user_client, fresh_device
):
    reservation = await _book(admin_client, fresh_device["id"])
    try:
        other = await user_client.get(f"/reservations/{reservation['id']}/activity")
        assert (other.status_code, other.json()) == (404, {"detail": "Reservation not found"})
        assert (await _activity(admin_client, reservation["id"]))["reservation_id"] == (
            reservation["id"]
        )
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")
