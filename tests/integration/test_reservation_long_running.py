"""Integration tests for the holder's long-running test declaration (issue #1943).

`PUT /reservations/{id}/long-running` declares, `DELETE` clears; both answer the
reservation. Through the gateway, on the stack's real Postgres: the declaration is
read back through `GET /reservations/{id}` and the list, a second declaration keeps the
first time and replaces the note, another user (an admin who does not own it) gets
404 and changes nothing, a finished reservation is refused with 409, and the clear is
read back. Each test books its own fresh device and cancels its reservation in a
`finally` (TESTING.md, teardown contract).
"""

from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

REFUSAL = "Only a pending or active reservation can declare a long-running test"


async def _create_reservation(client, device_ids: list[str]) -> dict:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "purpose": "long-running integration",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _read(client, res_id: str) -> dict:
    resp = await client.get(f"/reservations/{res_id}")
    assert resp.status_code == 200
    return resp.json()


async def test_declare_read_back_redeclare_clear_read_back(user_client, visible_fresh_device):
    res = await _create_reservation(user_client, [visible_fresh_device["id"]])
    res_id = res["id"]
    try:
        assert res["status"] == "ACTIVE", f"create did not come back ACTIVE: {res}"
        assert res["long_running_declared_at"] is None
        assert res["long_running_note"] is None

        declared = await user_client.put(
            f"/reservations/{res_id}/long-running", json={"note": "week-long soak"}
        )
        assert declared.status_code == 200
        first_time = declared.json()["long_running_declared_at"]
        assert first_time is not None
        stored = await _read(user_client, res_id)
        assert (stored["long_running_declared_at"], stored["long_running_note"]) == (
            first_time,
            "week-long soak",
        )
        listed = await user_client.get("/reservations/", params={"search": res_id[:8]})
        assert listed.status_code == 200
        row = next(i for i in listed.json()["items"] if i["id"] == res_id)
        assert row["long_running_note"] == "week-long soak"

        again = await user_client.put(
            f"/reservations/{res_id}/long-running", json={"note": "traffic run"}
        )
        assert again.status_code == 200
        stored = await _read(user_client, res_id)
        assert (stored["long_running_declared_at"], stored["long_running_note"]) == (
            first_time,
            "traffic run",
        )

        cleared = await user_client.delete(f"/reservations/{res_id}/long-running")
        assert cleared.status_code == 200
        stored = await _read(user_client, res_id)
        assert (stored["long_running_declared_at"], stored["long_running_note"]) == (None, None)
    finally:
        await user_client.delete(f"/reservations/{res_id}")


async def test_an_admin_who_does_not_own_it_gets_404_and_changes_nothing(
    user_client, admin_client, visible_fresh_device
):
    res = await _create_reservation(user_client, [visible_fresh_device["id"]])
    res_id = res["id"]
    try:
        assert res["status"] == "ACTIVE", f"create did not come back ACTIVE: {res}"
        assert (
            await user_client.put(f"/reservations/{res_id}/long-running", json={"note": "mine"})
        ).status_code == 200
        before = await _read(user_client, res_id)
        put = await admin_client.put(
            f"/reservations/{res_id}/long-running", json={"note": "not mine"}
        )
        delete = await admin_client.delete(f"/reservations/{res_id}/long-running")
        for resp in (put, delete):
            assert (resp.status_code, resp.json()) == (404, {"detail": "Reservation not found"})
        after = await _read(user_client, res_id)
        assert (after["long_running_declared_at"], after["long_running_note"]) == (
            before["long_running_declared_at"],
            "mine",
        )
    finally:
        await user_client.delete(f"/reservations/{res_id}")


async def test_a_finished_reservation_is_refused_with_409(user_client, visible_fresh_device):
    res = await _create_reservation(user_client, [visible_fresh_device["id"]])
    res_id = res["id"]
    try:
        assert res["status"] == "ACTIVE", f"create did not come back ACTIVE: {res}"
        released = await user_client.put(f"/reservations/{res_id}/release")
        assert released.json()["status"] == "COMPLETED"
        put = await user_client.put(f"/reservations/{res_id}/long-running", json={"note": "late"})
        delete = await user_client.delete(f"/reservations/{res_id}/long-running")
        for resp in (put, delete):
            assert (resp.status_code, resp.json()) == (409, {"detail": REFUSAL})
        stored = await _read(user_client, res_id)
        assert (stored["long_running_declared_at"], stored["long_running_note"]) == (None, None)
    finally:
        await user_client.delete(f"/reservations/{res_id}")
