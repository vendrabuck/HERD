"""The first health poll of a booked device does not wait for a registry read, on a
running stack (issue #2216, OPS-POLL-4).

A new device gets a poll interval and is booked at once. The booking event inserts its
health row, due now. The scheduler read its poll registry before the device existed, up
to `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` (300 s by default) ago, and reads it again
only when that time is over; the tick that meets the row learns the interval from
inventory's batch answer and polls the device. So the row has a `last_polled_at` within
a tick (`HEALTH_POLL_SCHEDULER_TICK_SECONDS`, 30 s by default), where it took up to one
refresh more. What the poll finds is not this test's: the throwaway device has nothing
behind its driver.

The bound is above one tick, since a tick awaits its polls, and well below a refresh. A
run in which the registry happens to be read between the booking and the next tick
passes whatever the tick does with the row; the unit and live-Postgres suites
(`services/execution/tests/test_health_first_poll.py`,
`test_health_first_poll_live_pg.py`) place the read themselves. The compose stack runs
one poller, so the case of two is theirs too.

Teardown contract (docs/specs/TESTING.md): the reservation is released in a `finally`,
before `fresh_devices` deletes the device.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

# The reservation event's trip to execution: relay tick 5 s plus the consumer's fetch
# wait 5 s, with room for a busy stack.
EVENT_WAIT_SECONDS = 30
# One 30 s tick, after the tick that may be running, which awaits all its polls.
TICK_WAIT_SECONDS = 120
PAGE = 500


async def _health_row(client, device_id: str) -> dict | None:
    skip = 0
    while True:
        resp = await client.get("/execution/device-health", params={"skip": skip, "limit": PAGE})
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        for row in items:
            if row["device_id"] == device_id:
                return row
        if len(items) < PAGE:
            return None
        skip += PAGE


async def _wait_for_row(client, device_id: str, seconds: float, holds) -> dict | None:
    """Read the row until `holds(row)` or the bound runs out; returns the last read."""
    deadline = time.monotonic() + seconds
    while True:
        row = await _health_row(client, device_id)
        if (row is not None and holds(row)) or time.monotonic() >= deadline:
            return row
        await asyncio.sleep(1)


@pytest.mark.timeout(EVENT_WAIT_SECONDS + TICK_WAIT_SECONDS + 60)
async def test_a_booked_device_with_a_new_interval_is_polled_in_the_next_tick(
    admin_client, fresh_devices
):
    (device,) = await fresh_devices(1)
    device_id = device["id"]
    opted_in = await admin_client.put(
        f"/inventory/devices/{device_id}", json={"poll_interval_seconds": 3600}
    )
    assert opted_in.status_code == 200, opted_in.text
    assert opted_in.json()["resolved_poll_interval_seconds"] == 3600
    now = datetime.now(timezone.utc)
    booking = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": f"first health poll {uuid.uuid4().hex[:8]}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert booking.status_code == 201, booking.text
    try:
        row = await _wait_for_row(admin_client, device_id, EVENT_WAIT_SECONDS, lambda _: True)
        assert row is not None, "the booking inserted no health row"
        row = await _wait_for_row(
            admin_client, device_id, TICK_WAIT_SECONDS, lambda row: row["last_polled_at"]
        )
        assert row["last_polled_at"], f"the device was not polled; its row: {row}"
    finally:
        release = await admin_client.put(f"/reservations/{booking.json()['id']}/release")
        assert release.status_code == 200, release.text
