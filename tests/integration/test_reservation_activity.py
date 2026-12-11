"""Activity through HERD on a running stack (issue #1944, RES-ACTIVITY-1 to
RES-ACTIVITY-8, CFG-RUN-11).

- An execute through the API, naming the caller's reservation, reaches reservations
  through execution's outbox, HERD_EXECUTION, and the activity consumer: the
  reservation's `active_device_hours` becomes at least 1 within a bound.
- An early release ends the measured window at the release time.
- Another user reads 404 `Reservation not found`; an admin reads the figures.
- The surfaces of issue #1946 (RES-ACTIVITY-10, OPS-REPORT-18 to OPS-REPORT-20): with
  two devices booked and an execute on one, the reservations list item carries at
  least 1 active device-hour of at least 2 reserved, and the utilization report's
  activity section has the user's row, a group row, and a row per device, the device
  that was not acted on at 0 active hours.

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


async def _book(client, device_id: str, *more: str) -> dict:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id, *more],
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


async def _execute(client, device_id: str, reservation_id: str) -> None:
    run = await client.post(
        "/execution/execute",
        json={
            "device_id": device_id,
            "action": "status",
            "user_id": str(uuid.uuid4()),
            "reservation_id": reservation_id,
        },
    )
    assert run.status_code == 201, run.text


async def _list_item(client, reservation: dict) -> dict:
    resp = await client.get(
        "/reservations/", params={"search": reservation["purpose"], "limit": 50}
    )
    assert resp.status_code == 200, resp.text
    (item,) = [i for i in resp.json()["items"] if i["id"] == reservation["id"]]
    return item


@pytest.mark.timeout(60)
async def test_the_list_item_and_the_report_rows_carry_an_execute(admin_client, fresh_devices):
    acted, untouched = await fresh_devices(2)
    reservation = await _book(admin_client, acted["id"], untouched["id"])
    try:
        await _execute(admin_client, acted["id"], reservation["id"])
        deadline = time.monotonic() + ACTIVITY_WAIT_SECONDS
        item = await _list_item(admin_client, reservation)
        while item["activity"]["active_device_hours"] < 1 and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            item = await _list_item(admin_client, reservation)
        summary = item["activity"]
        assert summary["measured"] is True, summary
        assert summary["active_device_hours"] >= 1, summary
        assert summary["reserved_device_hours"] >= 2, summary
        assert summary["scope"] == SCOPE
        assert summary["since"] is not None

        now = datetime.now(timezone.utc)
        params = {
            "start": (now - timedelta(hours=2)).isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
        }
        resp = await admin_client.get("/reservations/reports/utilization", params=params)
        assert resp.status_code == 200, resp.text
        section = resp.json()["activity"]
        assert section["scope"] == SCOPE
        (user_row,) = [r for r in section["by_user"] if r["id"] == reservation["user_id"]]
        assert user_row["active_device_hours"] >= 1
        assert user_row["reserved_device_hours"] >= 2
        assert section["by_group"], section
        assert max(r["active_device_hours"] for r in section["by_group"]) >= 1
        devices = {r["id"]: r for r in section["by_device"]}
        assert devices[acted["id"]]["active_device_hours"] >= 1
        assert devices[untouched["id"]]["active_device_hours"] == 0
        assert devices[untouched["id"]]["reserved_device_hours"] >= 1
        assert devices[acted["id"]]["name"] == acted["name"]

        csv_resp = await admin_client.get(
            "/reservations/reports/utilization.csv", params={**params, "section": "activity"}
        )
        assert csv_resp.status_code == 200, csv_resp.text
        assert csv_resp.text.splitlines()[0] == (
            "scope,id,name,active_device_hours,reserved_device_hours,"
            "declared_long_running_device_hours,of_which_cancelled_device_hours"
        )
        assert f"device,{untouched['id']}," in csv_resp.text
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")
