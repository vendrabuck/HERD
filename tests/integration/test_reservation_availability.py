"""Integration tests for POST /reservations/availability and the 409 conflicts list (#1939).

One user books a device for a future window; another user, who can see the device,
asks whether it is free over an overlapping window and is told it is busy until the
first booking ends, with no holder named; their create of that window is refused
with the same facts beside the unchanged sentence; an admin's answer names the
holding reservation. A device outside the asker's visibility is refused like a device
that does not exist.
"""

from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _instant(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _book(client, device_id: str, start: datetime, end: datetime) -> dict:
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": "availability integration",
            "start_time": _iso(start),
            "end_time": _iso(end),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _cancel(client, reservation_id: str) -> None:
    resp = await client.delete(f"/reservations/{reservation_id}")
    assert resp.status_code in (204, 404), resp.text


async def test_a_busy_device_is_answered_with_its_free_time_and_the_create_agrees(
    admin_client, user_client, visible_fresh_device
):
    device_id = visible_fresh_device["id"]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    held_start, held_end = now + timedelta(hours=2), now + timedelta(hours=4)
    asked_start, asked_end = now + timedelta(hours=3), now + timedelta(hours=5)
    held = await _book(admin_client, device_id, held_start, held_end)
    refused_id = None
    try:
        answer = await user_client.post(
            "/reservations/availability",
            json={
                "device_ids": [device_id],
                "start_time": _iso(asked_start),
                "end_time": _iso(asked_end),
            },
        )
        assert answer.status_code == 200, answer.text
        [entry] = answer.json()["devices"]
        assert set(entry) == {
            "device_id",
            "exclusive",
            "free",
            "free_at",
            "free_at_is_lower_bound",
            "busy",
        }
        assert (entry["device_id"], entry["exclusive"], entry["free"]) == (device_id, True, False)
        assert _instant(entry["free_at"]) == held_end
        assert entry["free_at_is_lower_bound"] is False
        [run] = entry["busy"]
        assert set(run) == {"start_time", "end_time"}
        assert (_instant(run["start_time"]), _instant(run["end_time"])) == (held_start, held_end)
        assert held["id"] not in answer.text

        created = await user_client.post(
            "/reservations/",
            json={
                "device_ids": [device_id],
                "start_time": _iso(asked_start),
                "end_time": _iso(asked_end),
            },
        )
        if created.status_code == 201:
            refused_id = created.json()["id"]
        assert created.status_code == 409, created.text
        body = created.json()
        assert body["detail"] == (
            f"Time conflict: devices ['{device_id}'] already reserved in the requested window"
        )
        assert body["conflicts"] == [
            {
                "device_id": device_id,
                "free_at": entry["free_at"],
                "free_at_is_lower_bound": entry["free_at_is_lower_bound"],
                "busy": entry["busy"],
            }
        ]
        assert held["id"] not in created.text

        as_admin = await admin_client.post(
            "/reservations/availability",
            json={
                "device_ids": [device_id],
                "start_time": _iso(asked_start),
                "end_time": _iso(asked_end),
            },
        )
        assert as_admin.status_code == 200, as_admin.text
        [admin_entry] = as_admin.json()["devices"]
        assert [r["reservation_ids"] for r in admin_entry["busy"]] == [[held["id"]]]

        after = await user_client.post(
            "/reservations/availability",
            json={
                "device_ids": [device_id],
                "start_time": _iso(held_end),
                "end_time": _iso(asked_end),
            },
        )
        assert after.json()["devices"][0]["free"] is True
    finally:
        if refused_id:
            await _cancel(user_client, refused_id)
        await _cancel(admin_client, held["id"])


async def test_a_device_the_user_cannot_see_is_refused_like_one_that_does_not_exist(
    user_client, fresh_devices, visible_fresh_device
):
    [hidden] = await fresh_devices(1)
    now = datetime.now(timezone.utc)
    window = {
        "start_time": _iso(now + timedelta(hours=2)),
        "end_time": _iso(now + timedelta(hours=3)),
    }
    refused = [
        await user_client.post("/reservations/availability", json={"device_ids": ids, **window})
        for ids in (
            [hidden["id"]],
            ["00000000-0000-4000-8000-000000000000"],
            [visible_fresh_device["id"], hidden["id"]],
        )
    ]
    assert [(r.status_code, r.json()) for r in refused] == [
        (403, {"detail": "You do not have access to one or more requested devices"})
    ] * 3
