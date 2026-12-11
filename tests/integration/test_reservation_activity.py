"""Activity through HERD on a running stack (issues #1944, #1945 and #1946,
RES-ACTIVITY-1 to RES-ACTIVITY-8, RES-ACTIVITY-10, RES-ACTIVITY-11, CFG-RUN-11,
CFG-VER-16, OPS-REPORT-18 to OPS-REPORT-20).

- An execute through the API, naming the caller's reservation, reaches reservations
  through execution's outbox, HERD_EXECUTION, and the activity consumer: the
  reservation's `active_device_hours` becomes at least 1 within a bound.
- An early release ends the measured window at the release time.
- Another user reads 404 `Reservation not found`; an admin reads the figures.
- A config version created on a booked device reaches reservations through
  inventory's outbox, HERD_INVENTORY, and the second durable, and is attributed to the
  reservation holding the device although it names none (issue #1945).
- A fork save that builds one connection counts both of its devices in that hour,
  recorded by reservations itself at the save, with no event (issue #1945).
- The surfaces of issue #1946 (RES-ACTIVITY-11, OPS-REPORT-18 to OPS-REPORT-20): with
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
in a `finally` before its device fixture deletes the device; the fork-save test then
deletes its topology through the checked helper and its cable, all before the device
fixture deletes the devices.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._topology_teardown import delete_topology_checked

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


async def _wait_for_active_devices(client, reservation_id: str, device_ids: set[str]) -> dict:
    """Poll the activity read until every device of `device_ids` has an active hour,
    or the bound runs out; returns the last answer."""
    deadline = time.monotonic() + ACTIVITY_WAIT_SECONDS
    while True:
        body = await _activity(client, reservation_id)
        active = {d["device_id"] for d in body["devices"] if d["active_hours"] >= 1}
        if device_ids <= active or time.monotonic() >= deadline:
            return body
        await asyncio.sleep(0.5)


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


@pytest.mark.timeout(60)
async def test_a_config_version_counts_for_the_reservation_holding_the_device(
    admin_client, fresh_device
):
    reservation = await _book(admin_client, fresh_device["id"])
    try:
        before = await _activity(admin_client, reservation["id"])
        assert before["active_device_hours"] == 0
        version = await admin_client.post(
            f"/inventory/devices/{fresh_device['id']}/config-versions",
            json={"config": {"vlan": 100}, "description": "activity integration"},
        )
        assert version.status_code == 201, version.text

        body = await _wait_for_active_devices(admin_client, reservation["id"], {fresh_device["id"]})
        assert body["active_device_hours"] == 1, body
        (device,) = body["devices"]
        assert device["last_activity_at"] is not None
        assert datetime.fromisoformat(device["last_activity_at"]) == datetime.fromisoformat(
            version.json()["created_at"]
        )
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


def _canvas(device_a_id: str, device_b_id: str, *, with_edge: bool) -> dict:
    """Two device nodes, joined by one committed L1 edge when `with_edge`."""
    edges = [
        {
            "id": "e1",
            "source": "nA",
            "target": "nB",
            "data": {"layer": "L1", "isProposal": False},
        }
    ]
    return {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": device_a_id}}},
            {"id": "nB", "data": {"device": {"id": device_b_id}}},
        ],
        "edges": edges if with_edge else [],
    }


@pytest.mark.timeout(60)
async def test_a_fork_save_counts_both_ends_of_the_connection_it_builds(
    admin_client, fresh_devices
):
    devices = await fresh_devices(2)
    a_id, b_id = devices[0]["id"], devices[1]["id"]
    cable = await admin_client.post(
        "/cabling/connections",
        json={
            "device_a_id": a_id,
            "port_a": "eth1",
            "device_b_id": b_id,
            "port_b": "eth1",
            "connection_type": "L1",
        },
    )
    assert cable.status_code in (200, 201), cable.text
    topology = await admin_client.post(
        "/cabling/topologies", json={"name": f"int-activity-{uuid.uuid4().hex[:8]}"}
    )
    assert topology.status_code in (200, 201), topology.text
    topology_id = topology.json()["id"]
    reservation_id: str | None = None
    try:
        put = await admin_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": _canvas(a_id, b_id, with_edge=False)},
        )
        assert put.status_code == 200, put.text
        now = datetime.now(timezone.utc)
        created = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [a_id, b_id],
                "topology_id": topology_id,
                "purpose": f"activity fork save {uuid.uuid4().hex[:8]}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        reservation_id = created.json()["id"]
        assert (await _activity(admin_client, reservation_id))["active_device_hours"] == 0

        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": _canvas(a_id, b_id, with_edge=True)},
        )
        assert saved.status_code == 200, saved.text
        (wire,) = saved.json()["built"]
        assert {wire["device_a_id"], wire["device_b_id"]} == {a_id, b_id}, wire

        # Recorded by the save request itself, so the first read already has it; the
        # wait only absorbs a slow stack.
        body = await _wait_for_active_devices(admin_client, reservation_id, {a_id, b_id})
        assert {d["device_id"]: d["active_hours"] for d in body["devices"]} == {
            a_id: 1,
            b_id: 1,
        }, body
        assert body["active_device_hours"] == 2
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        await delete_topology_checked(admin_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{cable.json()['id']}")
