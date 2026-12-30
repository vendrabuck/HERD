"""A device whose release inventory did not take, on a running stack (issue #2384,
RES-HOLD-12): inventory is stopped, an active reservation is cancelled, inventory is
started again, and the device is AVAILABLE after a tick of the sweep, so it can be booked
from now.

The second test runs the query the operations runbook gives for a device an earlier release
left RESERVED, which no debt names. The third sets a reserved device MAINTENANCE or OFFLINE
as an admin does, and the status outlasts the reservation (issue #2531). The fourth starts a
scheduled reservation on a device that is out of use: the status stands, and once an admin
sets the device AVAILABLE the sweep sets it RESERVED (issue #2532, RES-HOLD-15). Self-seeded;
inventory is started again whatever fails.
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ._reservation_teardown import cancel_reservation_checked
from .conftest import _psql
from .test_outbox_durability import _compose

pytestmark = pytest.mark.asyncio

# The runbook's query; tests/unit/test_housekeeping_queries.py holds the two alike.
QUERY = Path(__file__).with_name("devices_left_reserved.sql")


def _sql(statement: str) -> str:
    done = _psql(statement, tuples_only=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _owed(reservation_id: str) -> set[str]:
    rid = uuid.UUID(reservation_id)
    return set(
        _sql(
            f"SELECT device_id FROM reservations.owed_releases WHERE reservation_id = '{rid}'"
        ).split()
    )


async def _status(client, device_id: str) -> str | None:
    """The device's status, or None while inventory does not answer."""
    found = await client.get(f"/inventory/devices/{device_id}")
    return found.json()["status"] if found.status_code == 200 else None


async def _book(client, *device_ids: str) -> dict:
    now = datetime.now(timezone.utc)
    booked = await client.post(
        "/reservations/",
        json={
            "device_ids": list(device_ids),
            "purpose": "owed release",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert booked.status_code == 201, booked.text
    assert booked.json()["status"] == "ACTIVE"
    return booked.json()


async def _until(what: str, seconds: float, holds) -> None:
    deadline = time.monotonic() + seconds
    while not await holds():
        assert time.monotonic() < deadline, f"not within {seconds:.0f} s: {what}"
        await asyncio.sleep(0.5)


@pytest.mark.timeout(240)
async def test_a_release_during_an_inventory_outage_is_made_once_it_is_over(
    admin_client, fresh_devices
):
    first, second = [d["id"] for d in await fresh_devices(2)]
    booked = await _book(admin_client, first, second)
    again = None
    try:
        assert await _status(admin_client, first) == "RESERVED"
        stopped = await _compose("stop", "-t", "5", "inventory")
        if stopped is None or stopped.returncode != 0:
            pytest.skip("could not stop inventory")
        try:
            cancelled = await admin_client.delete(f"/reservations/{booked['id']}")
            assert cancelled.status_code == 204, cancelled.text
            assert _owed(booked["id"]) == {first, second}
        finally:
            await _compose("start", "inventory", timeout=120.0)

        async def both_free():
            return {await _status(admin_client, d) for d in (first, second)} == {"AVAILABLE"}

        await _until("both devices AVAILABLE", 150, both_free)
        assert _owed(booked["id"]) == set()
        again = await _book(admin_client, first, second)
    finally:
        await admin_client.delete(f"/reservations/{booked['id']}")
        if again is not None:
            await admin_client.delete(f"/reservations/{again['id']}")


async def test_the_runbooks_query_lists_a_reserved_device_nothing_holds(
    admin_client, fresh_devices
):
    def listed() -> set[str]:
        return {line.split("|")[0] for line in _sql(QUERY.read_text()).splitlines()}

    left, held = [d["id"] for d in await fresh_devices(2)]
    booked = await _book(admin_client, held)
    try:
        for status, there in (("RESERVED", True), ("AVAILABLE", False)):
            put = await admin_client.put(f"/inventory/devices/{left}", json={"status": status})
            assert put.status_code == 200, put.text
            assert (left in listed()) is there
            assert held not in listed()
    finally:
        await admin_client.delete(f"/reservations/{booked['id']}")


@pytest.mark.parametrize("status", ["MAINTENANCE", "OFFLINE"])
@pytest.mark.parametrize("end", ["cancel", "release", "taken off"])
async def test_a_status_an_admin_sets_on_a_reserved_device_outlasts_the_reservation(
    admin_client, fresh_devices, end, status
):
    """Set through inventory's own route while the reservation is ACTIVE (issue #2531). The
    end leaves it, owes nothing, and a booking that starts now is refused."""
    device, kept = [d["id"] for d in await fresh_devices(2)]
    booked = await _book(admin_client, device, kept)
    url, live = f"/reservations/{booked['id']}", True
    try:
        assert await _status(admin_client, device) == "RESERVED"
        put = await admin_client.put(f"/inventory/devices/{device}", json={"status": status})
        assert put.status_code == 200, put.text
        if end == "cancel":
            ended = await admin_client.delete(url)
        elif end == "release":
            ended = await admin_client.put(f"{url}/release")
        else:
            ended = await admin_client.patch(url, json={"device_ids": [kept]})
        assert ended.is_success, ended.text
        live = end == "taken off"

        kept_status = "RESERVED" if end == "taken off" else "AVAILABLE"
        assert await _status(admin_client, kept) == kept_status
        assert (await _status(admin_client, device), _owed(booked["id"])) == (status, set())
        now = datetime.now(timezone.utc)
        refused = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [device],
                "purpose": "owed release",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert refused.status_code == 422, refused.text
        assert "not available" in refused.text
    finally:
        if live:
            await cancel_reservation_checked(admin_client, booked["id"])


@pytest.mark.timeout(360)
@pytest.mark.parametrize("status", ["MAINTENANCE", "OFFLINE"])
async def test_a_device_out_of_use_at_a_scheduled_start_is_reserved_once_it_is_back(
    admin_client, fresh_devices, status
):
    """The booking is made for later and its start is then moved up in the database, so the
    stack's own sweep starts it."""
    [device] = [d["id"] for d in await fresh_devices(1)]
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    booked = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": [device],
            "purpose": "owed release",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert (booked.status_code, booked.json()["status"]) == (201, "PENDING"), booked.text
    rid = uuid.UUID(booked.json()["id"])

    async def set_by_an_admin(to: str) -> None:
        put = await admin_client.put(f"/inventory/devices/{device}", json={"status": to})
        assert put.status_code == 200, put.text

    async def active():
        found = await admin_client.get(f"/reservations/{rid}")
        return found.json()["status"] == "ACTIVE"

    async def reserved():
        return await _status(admin_client, device) == "RESERVED"

    try:
        await set_by_an_admin(status)
        _sql(f"UPDATE reservations.reservations SET start_time = now() WHERE id = '{rid}'")
        await _until("the reservation ACTIVE", 150, active)
        assert await _status(admin_client, device) == status
        await set_by_an_admin("AVAILABLE")
        await _until("the device RESERVED", 150, reserved)
    finally:
        await cancel_reservation_checked(admin_client, str(rid))
    assert await _status(admin_client, device) == "AVAILABLE"
