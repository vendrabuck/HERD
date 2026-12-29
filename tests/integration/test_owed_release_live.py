"""A device whose release inventory did not take, on a running stack (issue #2384,
RES-HOLD-12): inventory is stopped, an active reservation is cancelled, inventory is
started again, and the device is AVAILABLE after a tick of the sweep, so it can be booked
from now.

The other test runs the query the operations runbook gives for a device an earlier release
left RESERVED, which no debt names. Self-seeded; inventory is started again whatever fails.
"""

import asyncio
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from .conftest import REPO_ROOT, _psql
from .test_outbox_durability import _compose

pytestmark = pytest.mark.asyncio

RUNBOOK_HEADING = "### Devices left RESERVED with no reservation\n"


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
    _before, section = (REPO_ROOT / "docs/OPERATIONS.md").read_text().split(RUNBOOK_HEADING)
    step = re.split(r"^#{2,3} ", section, flags=re.M)[0]
    [query] = re.findall(r"^```sql\n(.*?)^```$", step, re.M | re.S)

    def listed() -> set[str]:
        return {line.split("|")[0] for line in _sql(query).splitlines()}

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
