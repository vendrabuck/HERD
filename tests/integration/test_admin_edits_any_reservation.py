"""An admin edits a regular user's reservation on a running stack (issue #2164).

The owner decided on 2026-12-20 that an admin and a superadmin may make every edit of a
reservation that its owner may, on any user's reservation (RES-PATCH-2, RES-RELEASE-2,
RES-FORK-4), that an admin adds to it only devices its owner can see (RES-PATCH-7), and
that a regular user who does not own it still can make none of them.

- The session's regular user books an ACTIVE reservation of a device a device group
  shows them. An admin, once the seed superadmin and once a plain admin made for the
  test, then shortens its end time, is refused (403) adding a device the owner cannot
  see, adds a device the owner can see, saves the fork, and finally releases it. Between
  the admin's add and save the OWNER changes the device set, keeping the device the
  admin added, and commits the fork as the editor does. Each change lands on the
  owner's row, which stays theirs, and the row's `modified_by` names whoever acted last.
  `GET /reservations/{id}` still answers the admin 404 (RES-VIEW-2), and the admin
  lookup the page uses instead (the list with `all=true` and the exact `id` filter,
  RES-VIEW-4, RES-LIST-16) answers that row alone.
- The seed superadmin's fork canvas draft (the editor's autosave) of the regular user's
  reservation naming a device the owner cannot see is refused (403) and not stored, and
  the owner's later Commit lands; a draft naming a device the owner can see is stored
  (RES-FORK-4).
- `GET /reservations/{id}/owner-device-access` (RES-PATCH-16, issue #2169), which the page
  marks devices from, answers an admin with the ids the owner sees and says of each
  device what the PATCH then does: 200 for one in the answer, 403 for one outside it. It
  tells the owner only that nothing is judged.
- A plain admin adds to the seed superadmin's reservation a device in no device group:
  the owner is an admin, so the add is not judged against device groups (RES-PATCH-7),
  and the access read says so.
- A second regular user, made for the test, gets the 404 an unknown id gets on the edit,
  the release, the cancel, the fork canvas, the fork save, and the owner's device access
  of the same reservation, and nothing changes.

Teardown contract (docs/specs/TESTING.md): the reservation is released or cancelled in a
`finally` before the group scaffolding and then the device fixtures are torn down; no
cable or topology is made. The plain admin is set back to role user and deactivated
(auth has no user delete).
"""

from __future__ import annotations

import contextlib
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


@contextlib.asynccontextmanager
async def _plain_admin(admin_client, base_url):
    """An account with role admin (not superadmin), made for the test: registered,
    promoted by the seed superadmin, and set back to role user and deactivated at the
    end."""
    email = f"int-2164-admin-{uuid.uuid4().hex[:10]}@example.com"
    password = f"Pw-{uuid.uuid4().hex}"
    resp = await admin_client.post(
        "/auth/register",
        json={"email": email, "password": password, "username": email.split("@")[0]},
    )
    resp.raise_for_status()
    user_id = resp.json()["id"]
    try:
        promoted = await admin_client.put(f"/auth/users/{user_id}/role", json={"role": "admin"})
        assert promoted.status_code == 200, promoted.text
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
            assert (await _me(client))["role"] == "admin"
            yield client
    finally:
        await admin_client.put(f"/auth/users/{user_id}/role", json={"role": "user"})
        await admin_client.post(f"/auth/users/{user_id}/deactivate")


@contextlib.asynccontextmanager
async def _acting_admin(who: str, admin_client, base_url):
    """The admin who edits: the seed superadmin, or a plain admin made for the test."""
    if who == "superadmin":
        assert (await _me(admin_client))["role"] == "superadmin"
        yield admin_client
        return
    async with _plain_admin(admin_client, base_url) as client:
        yield client


@pytest.fixture
async def owner_devices(admin_client, user_client, fresh_devices):
    """Three devices the session's regular user can see, through a user group holding
    only them and a device group granted to it, and one device they cannot see."""
    visible = await fresh_devices(3)
    (hidden,) = await fresh_devices(1)
    owner = await _me(user_client)
    suffix = uuid.uuid4().hex[:8]
    user_group_id = device_group_id = None
    try:
        ug = await admin_client.post(
            "/auth/groups", json={"name": f"int-2164-ug-{suffix}", "description": "2164"}
        )
        ug.raise_for_status()
        user_group_id = ug.json()["id"]
        (
            await admin_client.post(
                f"/auth/groups/{user_group_id}/members/bulk", json={"user_ids": [owner["id"]]}
            )
        ).raise_for_status()
        dg = await admin_client.post(
            "/inventory/device-groups",
            json={"name": f"int-2164-dg-{suffix}", "description": "2164"},
        )
        dg.raise_for_status()
        device_group_id = dg.json()["id"]
        (
            await admin_client.post(
                f"/inventory/device-groups/{device_group_id}/devices/bulk",
                json={"device_ids": [d["id"] for d in visible]},
            )
        ).raise_for_status()
        (
            await admin_client.post(
                f"/inventory/device-groups/{device_group_id}/permissions/bulk",
                json={"user_group_ids": [user_group_id]},
            )
        ).raise_for_status()
        yield [d["id"] for d in visible], hidden["id"]
    finally:
        if device_group_id:
            await admin_client.delete(f"/inventory/device-groups/{device_group_id}")
        if user_group_id:
            await admin_client.delete(f"/auth/groups/{user_group_id}")


OWNER_CANNOT_SEE = (
    "The reservation's owner does not have access to one or more of the devices being added"
)


async def _save_fork(client, rid: str, *device_ids: str) -> int:
    """Read the fork (created on first read, RES-FORK-5) and save a canvas of the
    devices, as the editor's Commit does; answers the saved version number."""
    fork = await client.get(f"/reservations/{rid}/fork")
    assert fork.status_code == 200, fork.text
    versions = fork.json()["versions"]
    before = max((v["version_number"] for v in versions), default=0)
    saved = await client.post(
        f"/reservations/{rid}/fork/save", json={"canvas_data": _canvas(*device_ids)}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["version_number"] > before
    return saved.json()["version_number"]


@pytest.mark.timeout(90)
@pytest.mark.parametrize("who", ["superadmin", "admin"])
async def test_an_admin_edits_a_regular_users_active_reservation(
    who, admin_client, base_url, user_client, owner_devices
):
    async with _acting_admin(who, admin_client, base_url) as acting_admin:
        await _admin_edits(acting_admin, admin_client, user_client, owner_devices)


async def _admin_edits(acting_admin, admin_client, user_client, owner_devices):
    (v1, v2, v3), hidden = owner_devices
    owner = await _me(user_client)
    admin = await _me(acting_admin)
    assert owner["role"] == "user"
    reservation = await _book_as(user_client, v1)
    rid = reservation["id"]
    ended = False
    try:
        # The by-id read stays the owner's; the exact-id admin lookup answers the row.
        by_id = await acting_admin.get(f"/reservations/{rid}")
        assert (by_id.status_code, by_id.json()) == (404, {"detail": "Reservation not found"})
        lookup = await acting_admin.get("/reservations/", params={"all": "true", "id": rid})
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["total"] == 1
        (found,) = lookup.json()["items"]
        assert (found["id"], found["user_id"], found["purpose"], found["status"]) == (
            rid,
            owner["id"],
            reservation["purpose"],
            "ACTIVE",
        )
        assert found["device_ids"] == [v1]

        # End time: shortened by 30 minutes.
        new_end = datetime.fromisoformat(reservation["end_time"]) - timedelta(minutes=30)
        patched = await acting_admin.patch(
            f"/reservations/{rid}", json={"end_time": new_end.isoformat()}
        )
        assert patched.status_code == 200, patched.text
        row = await _owner_read(user_client, rid)
        assert datetime.fromisoformat(row["end_time"]) == new_end
        assert row["user_id"] == owner["id"]
        assert row["modified_by"] == admin["id"]

        # Devices: a device the owner cannot see is refused, and nothing changes.
        refused = await acting_admin.patch(
            f"/reservations/{rid}", json={"device_ids": [v1, hidden]}
        )
        assert (refused.status_code, refused.json()) == (403, {"detail": OWNER_CANNOT_SEE})
        row = await _owner_read(user_client, rid)
        assert row["device_ids"] == [v1]
        untouched = await admin_client.get(f"/inventory/devices/{hidden}")
        assert untouched.json()["status"] == "AVAILABLE", untouched.text

        # A device the owner can see is added and held.
        patched = await acting_admin.patch(f"/reservations/{rid}", json={"device_ids": [v1, v2]})
        assert patched.status_code == 200, patched.text
        row = await _owner_read(user_client, rid)
        assert set(row["device_ids"]) == {v1, v2}
        held = await admin_client.get(f"/inventory/devices/{v2}")
        assert held.json()["status"] == "RESERVED", held.text

        # The owner still changes the device set, keeping the admin's device, and
        # commits the fork as the editor does (a PATCH of the union, then the save).
        patched = await user_client.patch(f"/reservations/{rid}", json={"device_ids": [v1, v2, v3]})
        assert patched.status_code == 200, patched.text
        assert set(patched.json()["device_ids"]) == {v1, v2, v3}
        await _save_fork(user_client, rid, v1, v2, v3)
        row = await _owner_read(user_client, rid)
        assert row["modified_by"] == owner["id"]

        # The admin saves the fork too.
        await _save_fork(acting_admin, rid, v1, v2, v3)

        # Release: the admin ends it early; it stays the owner's.
        released = await acting_admin.put(f"/reservations/{rid}/release")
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


@pytest.mark.timeout(90)
async def test_an_admins_fork_draft_is_judged_for_the_owner(
    admin_client, user_client, owner_devices
):
    (v1, v2, v3), hidden = owner_devices
    assert (await _me(admin_client))["role"] == "superadmin"
    reservation = await _book_as(user_client, v1)
    rid = reservation["id"]
    try:
        fork = await admin_client.get(f"/reservations/{rid}/fork")
        assert fork.status_code == 200, fork.text

        # A draft naming a device the owner cannot see is refused and not stored.
        refused = await admin_client.put(
            f"/reservations/{rid}/fork/canvas", json={"canvas_data": _canvas(v1, hidden)}
        )
        assert (refused.status_code, refused.json()) == (403, {"detail": OWNER_CANNOT_SEE})
        draft = await user_client.get(f"/reservations/{rid}/fork")
        assert draft.status_code == 200, draft.text
        assert hidden not in draft.text

        # The owner's Commit (a PATCH of the union, then the save) lands.
        patched = await user_client.patch(f"/reservations/{rid}", json={"device_ids": [v1, v2]})
        assert patched.status_code == 200, patched.text
        await _save_fork(user_client, rid, v1, v2)

        # A draft naming a device the owner can see, not yet on the reservation, is stored.
        stored = await admin_client.put(
            f"/reservations/{rid}/fork/canvas", json={"canvas_data": _canvas(v1, v2, v3)}
        )
        assert stored.status_code == 200, stored.text
        draft = await user_client.get(f"/reservations/{rid}/fork")
        assert draft.status_code == 200, draft.text
        assert v3 in draft.text
        assert set((await _owner_read(user_client, rid))["device_ids"]) == {v1, v2}
    finally:
        await user_client.delete(f"/reservations/{rid}")


@pytest.mark.timeout(90)
@pytest.mark.parametrize("who", ["superadmin", "admin"])
async def test_the_owners_device_access_says_what_an_admins_add_gets(
    who, admin_client, user_client, base_url, owner_devices
):
    """The answer the page marks from, against the save itself (issue #2169)."""
    (v1, v2, _), hidden = owner_devices
    reservation = await _book_as(user_client, v1)
    rid = reservation["id"]
    try:
        own = await user_client.get(f"/reservations/{rid}/owner-device-access")
        assert (own.status_code, own.json()) == (200, {"judged": False})

        async with _acting_admin(who, admin_client, base_url) as acting:
            answer = await acting.get(f"/reservations/{rid}/owner-device-access")
            assert answer.status_code == 200, answer.text
            body = answer.json()
            assert body["judged"] is True
            # Nothing an admin may not already read: inventory's own answer about the owner.
            visible = await acting.get(
                "/inventory/device-groups/visible-devices",
                params={"user_id": reservation["user_id"]},
            )
            assert visible.status_code == 200, visible.text
            assert body["device_ids"] == sorted(visible.json()["device_ids"])
            assert v2 in body["device_ids"]
            assert hidden not in body["device_ids"]

            refused = await acting.patch(f"/reservations/{rid}", json={"device_ids": [v1, hidden]})
            assert (refused.status_code, refused.json()) == (403, {"detail": OWNER_CANNOT_SEE})
            added = await acting.patch(f"/reservations/{rid}", json={"device_ids": [v1, v2]})
            assert added.status_code == 200, added.text
        assert set((await _owner_read(user_client, rid))["device_ids"]) == {v1, v2}
    finally:
        await user_client.delete(f"/reservations/{rid}")


@pytest.mark.timeout(60)
async def test_a_plain_admin_adds_to_the_superadmins_reservation_a_device_outside_every_group(
    admin_client, base_url, fresh_devices
):
    """An owner who is a superadmin sees every device by role, so the device a plain
    admin adds is not judged against device groups (RES-PATCH-7): both devices here
    are in no group that grants anyone a view."""
    booked, added = await fresh_devices(2)
    superadmin = await _me(admin_client)
    assert superadmin["role"] == "superadmin"
    reservation = await _book_as(admin_client, booked["id"])
    rid = reservation["id"]
    try:
        async with _plain_admin(admin_client, base_url) as plain_admin:
            admin = await _me(plain_admin)
            access = await plain_admin.get(f"/reservations/{rid}/owner-device-access")
            assert (access.status_code, access.json()) == (200, {"judged": False})
            patched = await plain_admin.patch(
                f"/reservations/{rid}", json={"device_ids": [booked["id"], added["id"]]}
            )
            assert patched.status_code == 200, patched.text
        row = await _owner_read(admin_client, rid)
        assert set(row["device_ids"]) == {booked["id"], added["id"]}
        assert row["user_id"] == superadmin["id"]
        assert row["modified_by"] == admin["id"]
        held = await admin_client.get(f"/inventory/devices/{added['id']}")
        assert held.json()["status"] == "RESERVED", held.text
    finally:
        await admin_client.delete(f"/reservations/{rid}")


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
            await other_user_client.put(
                f"/reservations/{rid}/fork/canvas",
                json={"canvas_data": _canvas(visible_fresh_device["id"])},
            ),
            await other_user_client.post(
                f"/reservations/{rid}/fork/save",
                json={"canvas_data": _canvas(visible_fresh_device["id"])},
            ),
            await other_user_client.get(f"/reservations/{rid}/owner-device-access"),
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
