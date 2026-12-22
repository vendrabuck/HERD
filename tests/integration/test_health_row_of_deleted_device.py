"""A device's health row goes with the device, on a running stack (issue #2134,
OPS-POLL-15).

The issue's own case: two devices are booked, which inserts their health rows through
the reservation event; the reservation is released and one device is deleted. After the
next poll of the rows, the admin list (`GET /device-health`) holds the kept device and
not the deleted one, neither in its items nor in its `total`.

A row of a booked device that has no poll interval comes due one registry refresh after
the last tick that met it (`HEALTH_POLL_REGISTRY_REFRESH_SECONDS`, 300 s by default), so
the test sets its own two rows due in Postgres and waits for the scheduler's next tick
(`HEALTH_POLL_SCHEDULER_TICK_SECONDS`, 30 s by default). The kept device's row moving
ahead again is the proof that a tick ran after that and met every row the test set due,
since they are the oldest due rows and one tick takes at least two. A tick may also land
between the device's deletion and the test's UPDATE and remove the deleted device's row
there; the UPDATE then finds the kept device's row alone, and the rest of the test holds
as it stands.

Not covered here: a deleted device the scheduler's cached registry still lists, whose
own device read answers 404. That needs a registry refresh between the device's creation
and its deletion, up to 300 s; `services/execution/tests/test_health_row_removal.py`
covers it.

Teardown contract (docs/specs/TESTING.md): the reservation is released before the test
deletes a device, and in a `finally` when the test fails before that; `fresh_devices`
deletes what is left. The kept device's health row stays after its device is deleted
there, until a tick removes it as OPS-POLL-15 says (about one registry refresh).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._device_teardown import delete_device_checked
from .conftest import _psql

pytestmark = pytest.mark.asyncio

# The reservation event's trip to execution: relay tick 5 s plus the consumer's fetch
# wait 5 s, with room for a busy stack.
EVENT_WAIT_SECONDS = 30
# One 30 s tick, after the tick that may be running, which awaits all its polls.
TICK_WAIT_SECONDS = 120
# The removal follows the reschedule in the same tick, after one inventory read that
# is bounded at 10 s.
REMOVAL_WAIT_SECONDS = 15
PAGE = 500


async def _health_rows(client) -> tuple[dict[str, dict], int]:
    """Every row of the admin list by device id, and the `total` of the last page."""
    rows: list[dict] = []
    while True:
        resp = await client.get(
            "/execution/device-health", params={"skip": len(rows), "limit": PAGE}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        rows += body["items"]
        if len(body["items"]) < PAGE:
            return {row["device_id"]: row for row in rows}, body["total"]


async def _wait_for_rows(client, seconds: float, holds) -> tuple[dict[str, dict], int]:
    """Read the list until `holds(rows, total)` or the bound runs out; returns the last
    read. The list counts and selects in two statements, so a read that meets a write
    between them can disagree with itself; such a read is taken again."""
    deadline = time.monotonic() + seconds
    while True:
        rows, total = await _health_rows(client)
        if holds(rows, total) or time.monotonic() >= deadline:
            return rows, total
        await asyncio.sleep(0.5)


@pytest.mark.timeout(EVENT_WAIT_SECONDS + TICK_WAIT_SECONDS + REMOVAL_WAIT_SECONDS + 30)
async def test_the_health_row_of_a_deleted_device_leaves_the_admin_list(
    admin_client, fresh_devices
):
    kept, deleted = [device["id"] for device in await fresh_devices(2)]
    now = datetime.now(timezone.utc)
    booking = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": [kept, deleted],
            "purpose": f"health row integration {uuid.uuid4().hex[:8]}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert booking.status_code == 201, booking.text
    reservation_id = booking.json()["id"]
    released = False
    try:
        rows, _ = await _wait_for_rows(
            admin_client, EVENT_WAIT_SECONDS, lambda rows, _: {kept, deleted} <= rows.keys()
        )
        assert {kept, deleted} <= rows.keys(), "the booking inserted no health rows"
        release = await admin_client.put(f"/reservations/{reservation_id}/release")
        assert release.status_code == 200, release.text
        released = True
    finally:
        if not released:
            await admin_client.delete(f"/reservations/{reservation_id}")

    await delete_device_checked(admin_client, deleted)
    gone = await admin_client.get(f"/inventory/devices/{deleted}")
    assert gone.status_code == 404, gone.text

    due = _psql(
        "UPDATE execution.device_health_status SET next_poll_at = 'epoch' "
        f"WHERE device_id IN ('{kept}', '{deleted}')"
    )
    # One row when a tick already removed the deleted device's row, else two.
    assert due.returncode == 0, due.stderr
    assert due.stdout.strip() in ("UPDATE 1", "UPDATE 2")

    def _tick_met_them(rows: dict[str, dict], _total: int = 0) -> bool:
        return datetime.fromisoformat(rows[kept]["next_poll_at"]) > now

    rows, _ = await _wait_for_rows(admin_client, TICK_WAIT_SECONDS, _tick_met_them)
    assert _tick_met_them(rows), "no tick reached the two due rows"

    rows, total = await _wait_for_rows(
        admin_client,
        REMOVAL_WAIT_SECONDS,
        lambda rows, total: deleted not in rows and total == len(rows),
    )
    assert deleted not in rows, f"the deleted device still has a health row: {rows[deleted]}"
    assert kept in rows
    assert total == len(rows)
