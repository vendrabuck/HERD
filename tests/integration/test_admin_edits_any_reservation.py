"""An admin edits a regular user's reservation on a running stack (issue #2164).

The owner decided on 2026-12-20 that an admin and a superadmin may make every edit of a
reservation that its owner may, on any user's reservation (RES-PATCH-2, RES-RELEASE-2,
RES-FORK-4), and that a regular user who does not own it still can make none of them.

- The session's regular user books an ACTIVE reservation of a device a device group
  shows them. The admin then shortens its end time, adds a device the owner cannot see,
  reads its fork (which creates it, RES-FORK-5) and saves the fork with both devices,
  and finally releases it. Each change lands on the owner's row, which stays theirs,
  and the row's `modified_by` names the admin. `GET /reservations/{id}` still answers
  the admin 404 (RES-VIEW-2), and the admin lookup the page uses instead (the list with
  `all=true`, searched by the id, RES-VIEW-4) finds the row.
- A second regular user, made for the test, gets the 404 an unknown id gets on the edit,
  the release, the cancel, and the fork save of the same reservation, and nothing
  changes.

Teardown contract (docs/specs/TESTING.md): the reservation is released or cancelled in a
`finally` before the device fixtures delete the devices; no cable or topology is made.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

pytestmark = pytest.mark.asyncio


async def _me(client) -> dict:
    resp = await client.get("/auth/me")
    resp.raise_for_status()
    return resp.json()


async def _book_as(client, device_id: str) -> dict:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": f"admin edits integration {uuid.uuid4().hex[:8]}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "ACTIVE", body
    return body


async def _owner_read(client, reservation_id: str) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _canvas(*device_ids: str) -> dict:
    return {
        "nodes": [
            {
                "id": f"n{i}",
                "type": "deviceNode",
                "position": {"x": 100 * i, "y": 0},
                "data": {"device": {"id": device_id}},
            }
            for i, device_id in enumerate(device_ids)
        ],
        "edges": [],
    }


@pytest.fixture
async def other_user_client(admin_client, base_url):
    """A second regular user, made for the test, who owns none of its reservations."""
    email = f"int-2164-{uuid.uuid4().hex[:10]}@example.com"
    password = f"Pw-{uuid.uuid4().hex}"
    resp = await admin_client.post(
        "/auth/register",
        json={"email": email, "password": password, "username": email.split("@")[0]},
    )
    resp.raise_for_status()
    async with httpx.AsyncClient(verify=False, timeout=30.0) as anon:
        login = await anon.post(
            f"{base_url}/auth/login", json={"email": email, "password": password}
        )
        login.raise_for_status()
        token = login.json()["access_token"]
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    ) as client:
        me = await _me(client)
        assert me["role"] == "user"
        yield client


@pytest.mark.timeout(60)
async def test_an_admin_edits_a_regular_users_active_reservation(
    admin_client, user_client, visible_fresh_device, fresh_devices
):
    (added,) = await fresh_devices(1)
    owner = await _me(user_client)
    admin = await _me(admin_client)
    assert owner["role"] == "user"
    reservation = await _book_as(user_client, visible_fresh_device["id"])
    rid = reservation["id"]
    ended = False
    try:
        # The by-id read stays the owner's; the admin lookup finds the row.
        by_id = await admin_client.get(f"/reservations/{rid}")
        assert (by_id.status_code, by_id.json()) == (404, {"detail": "Reservation not found"})
        lookup = await admin_client.get(
            "/reservations/", params={"all": "true", "search": rid, "limit": 5}
        )
        assert lookup.status_code == 200, lookup.text
        assert [i["id"] for i in lookup.json()["items"] if i["id"] == rid] == [rid]

        # End time: shortened by 30 minutes.
        new_end = datetime.fromisoformat(reservation["end_time"]) - timedelta(minutes=30)
        patched = await admin_client.patch(
            f"/reservations/{rid}", json={"end_time": new_end.isoformat()}
        )
        assert patched.status_code == 200, patched.text
        row = await _owner_read(user_client, rid)
        assert datetime.fromisoformat(row["end_time"]) == new_end
        assert row["user_id"] == owner["id"]
        assert row["modified_by"] == admin["id"]

        # Devices: the admin adds a device the owner cannot see.
        patched = await admin_client.patch(
            f"/reservations/{rid}",
            json={"device_ids": [visible_fresh_device["id"], added["id"]]},
        )
        assert patched.status_code == 200, patched.text
        row = await _owner_read(user_client, rid)
        assert set(row["device_ids"]) == {visible_fresh_device["id"], added["id"]}
        held = await admin_client.get(f"/inventory/devices/{added['id']}")
        assert held.json()["status"] == "RESERVED", held.text

        # The fork: read (created on first read) and saved by the admin.
        fork = await admin_client.get(f"/reservations/{rid}/fork")
        assert fork.status_code == 200, fork.text
        before = (
            max(v["version_number"] for v in fork.json()["versions"])
            if fork.json()["versions"]
            else 0
        )
        saved = await admin_client.post(
            f"/reservations/{rid}/fork/save",
            json={"canvas_data": _canvas(visible_fresh_device["id"], added["id"])},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["version_number"] > before

        # Release: the admin ends it early; it stays the owner's.
        released = await admin_client.put(f"/reservations/{rid}/release")
        assert released.status_code == 200, released.text
        ended = True
        row = await _owner_read(user_client, rid)
        assert row["status"] == "COMPLETED"
        assert row["user_id"] == owner["id"]
        assert row["modified_by"] == admin["id"]
    finally:
        # Cancelled by its owner, so the cleanup does not rest on the rule under test.
        if not ended:
            await user_client.delete(f"/reservations/{rid}")


@pytest.mark.timeout(60)
async def test_another_regular_user_can_change_nothing(
    admin_client, user_client, other_user_client, visible_fresh_device
):
    reservation = await _book_as(user_client, visible_fresh_device["id"])
    rid = reservation["id"]
    not_found = (404, {"detail": "Reservation not found"})
    try:
        attempts = [
            await other_user_client.patch(f"/reservations/{rid}", json={"purpose": "not mine"}),
            await other_user_client.patch(
                f"/reservations/{rid}",
                json={"end_time": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
            ),
            await other_user_client.put(f"/reservations/{rid}/release"),
            await other_user_client.post(
                f"/reservations/{rid}/fork/save",
                json={"canvas_data": _canvas(visible_fresh_device["id"])},
            ),
            await other_user_client.delete(f"/reservations/{rid}"),
        ]
        for resp in attempts:
            assert (resp.status_code, resp.json()) == not_found, (resp.request.method, resp.text)
        row = await _owner_read(user_client, rid)
        assert row["status"] == "ACTIVE"
        assert row["purpose"] == reservation["purpose"]
        assert row["end_time"] == reservation["end_time"]
        assert row["modified_by"] is None
    finally:
        await user_client.delete(f"/reservations/{rid}")
