"""Who may change a reservation: its owner, or an admin or superadmin whoever owns it.

Issue #998 pinned PATCH /{id} and PUT /{id}/release as owner only, an admin
included. The owner reversed that on 2026-12-20 (issue #2164): an admin and a
superadmin may make every edit of a reservation its owner may, on any user's
reservation, in the same statuses, and a regular user who does not own it still
gets the same 404 an unknown id gets, with nothing changed. GET /{id} stays owner
only for every role (RES-VIEW-2): other services read its answer as an ownership
check. An admin's change records the admin in `modified_by`, and its event names
the owner, who is the one notified.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from sqlalchemy import select

from tests._harness import TestSessionLocal

OWNER = uuid.uuid4()
DEVICE = uuid.uuid4()
ADDED = uuid.uuid4()
SVC = "app.services.reservation_service"
ROUTER = "app.routers.reservations"
ADMIN_ROLES = ["admin", "superadmin"]


def _payload(role: str) -> dict:
    return {"sub": str(uuid.uuid4()), "username": f"not-owner-{role}", "role": role}


async def _insert(status: ReservationStatus = ReservationStatus.ACTIVE) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    rid = uuid.uuid4()
    start = (
        now - timedelta(hours=1)
        if status != ReservationStatus.PENDING
        else now + timedelta(hours=1)
    )
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=OWNER,
                owner_name="owner",
                device_ids=[DEVICE],
                topology_type=TopologyType.PHYSICAL,
                purpose="owner purpose",
                start_time=start,
                end_time=start + timedelta(hours=3),
                status=status,
            )
        )
        await s.commit()
    return rid


async def _insert_active() -> uuid.UUID:
    return await _insert(ReservationStatus.ACTIVE)


async def _row(rid) -> Reservation:
    async with TestSessionLocal() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _events() -> list[OutboxEvent]:
    async with TestSessionLocal() as s:
        return list((await s.execute(select(OutboxEvent))).scalars().all())


async def _outbox_count() -> int:
    return len(await _events())


def _device(device_id: uuid.UUID) -> dict:
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
    }


@pytest.fixture(autouse=True)
def owner_role():
    """auth's answer to "is the owner an admin" (RES-PATCH-7): OWNER is a regular
    user here. test_admin_add_owner_role.py reads the real lookup over HTTP."""
    with patch(f"{SVC}._owner_is_admin", new=AsyncMock(return_value=False)) as read:
        yield read


@pytest.fixture
def inventory():
    update = AsyncMock()
    with (
        patch(f"{SVC}._update_device_statuses", new=update),
        patch(f"{SVC}._fetch_devices", new=AsyncMock(return_value=[])),
        patch(f"{SVC}._fetch_devices_best_effort", new=AsyncMock(return_value=[])),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
    ):
        yield update


async def _assert_untouched(rid, inventory):
    row = await _row(rid)
    assert row.status == ReservationStatus.ACTIVE
    assert row.purpose == "owner purpose"
    assert row.modified_by is None
    assert await _outbox_count() == 0
    inventory.assert_not_called()


# --- GET /{id} stays owner only (RES-VIEW-2) ---


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_non_owner_admin_get_by_id_is_404(make_client, inventory, role):
    rid = await _insert_active()
    async with make_client(_payload(role)) as client:
        resp = await client.get(f"/{rid}")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}


# --- PATCH /{id}: the owner or an admin (RES-PATCH-2, issue #2164) ---


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_patch_of_another_users_reservation_applies_and_tells_the_owner(
    make_client, inventory, role
):
    rid = await _insert_active()
    before = await _row(rid)
    new_end = (before.end_time.replace(tzinfo=timezone.utc) - timedelta(hours=1)).isoformat()
    caller = _payload(role)
    async with make_client(caller) as client:
        resp = await client.patch(f"/{rid}", json={"purpose": "admin rewrite", "end_time": new_end})
    assert resp.status_code == 200, resp.text
    assert resp.json()["purpose"] == "admin rewrite"
    row = await _row(rid)
    assert row.purpose == "admin rewrite"
    assert row.end_time.replace(tzinfo=timezone.utc) == datetime.fromisoformat(new_end)
    # The reservation stays the owner's; the change is recorded as the admin's.
    assert row.user_id == OWNER
    assert row.owner_name == "owner"
    assert row.modified_by == uuid.UUID(caller["sub"])
    (event,) = await _events()
    assert event.subject == "herd.reservations.updated"
    # The event names the owner, so the owner is the one notified.
    assert event.payload["user_id"] == str(OWNER)
    assert event.payload["end_time_changed"] is True


def _devices_answer():
    """The device reads of a PATCH that adds, answering every id asked for."""

    async def fetch(ids, token):
        return [_device(uuid.UUID(str(d))) for d in ids]

    return (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(
            f"{SVC}._fetch_devices_best_effort",
            new=AsyncMock(side_effect=lambda ids: [_device(uuid.UUID(str(d))) for d in ids]),
        ),
    )


def _owner_sees(*device_ids: uuid.UUID) -> AsyncMock:
    """The owner's visibility, as inventory's visible-devices lookup answers it."""
    return AsyncMock(return_value={str(d) for d in device_ids})


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_device_patch_of_another_users_active_reservation_holds_the_added_device(
    make_client, inventory, owner_role, role
):
    """The admin adds a device the OWNER can see: the add lands. The owner's
    visibility is asked of inventory for the owner, with the admin's token; the
    stored device is outside it, and is not judged again (RES-PATCH-7)."""
    rid = await _insert_active()
    owner_sees = _owner_sees(ADDED)
    fetch_devices, fetch_best_effort = _devices_answer()
    with (
        fetch_devices,
        fetch_best_effort,
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=owner_sees),
    ):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(f"/{rid}", json={"device_ids": [str(DEVICE), str(ADDED)]})
    assert resp.status_code == 200, resp.text
    owner_sees.assert_awaited_once_with(OWNER, "fake-token")
    owner_role.assert_awaited_once_with(OWNER)
    assert {str(d) for d in (await _row(rid)).device_ids} == {str(DEVICE), str(ADDED)}
    # The added device is held for the owner's reservation, as on the owner's edit.
    assert [(list(map(str, c.args[0])), c.args[1]) for c in inventory.call_args_list] == [
        ([str(ADDED)], "RESERVED")
    ]
    (event,) = await _events()
    assert event.payload["user_id"] == str(OWNER)
    assert event.payload["added_device_ids"] == [str(ADDED)]


async def _assert_device_set_untouched(rid, inventory):
    row = await _row(rid)
    assert {str(d) for d in row.device_ids} == {str(DEVICE)}
    assert row.purpose == "owner purpose"
    assert row.modified_by is None
    assert await _outbox_count() == 0
    inventory.assert_not_called()


@pytest.mark.parametrize("role", ADMIN_ROLES)
@pytest.mark.parametrize("status", [ReservationStatus.ACTIVE, ReservationStatus.PENDING])
async def test_admin_add_of_a_device_the_owner_cannot_see_is_403_and_changes_nothing(
    make_client, inventory, role, status
):
    """The owner sees the stored device but not the added one: the add is refused
    with RES-PATCH-7's fixed owner wording, before any device read, and nothing
    changes."""
    rid = await _insert(status)
    owner_sees = _owner_sees(DEVICE)
    fetch_devices = AsyncMock(return_value=[])
    with (
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=owner_sees),
        patch(f"{SVC}._fetch_devices", new=fetch_devices),
    ):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(
                f"/{rid}",
                json={"device_ids": [str(DEVICE), str(ADDED)], "purpose": "admin rewrite"},
            )
    assert resp.status_code == 403
    assert resp.json() == {
        "detail": (
            "The reservation's owner does not have access to one or more of the devices being added"
        )
    }
    owner_sees.assert_awaited_once_with(OWNER, "fake-token")
    fetch_devices.assert_not_called()
    await _assert_device_set_untouched(rid, inventory)


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_add_is_refused_when_any_added_device_is_outside_the_owners_set(
    make_client, inventory, role
):
    """Two devices added, one the owner sees and one they do not: refused, since
    every added device is judged. The stored device, which the owner does not see
    here, is not what decides it (the add test above passes with it outside the
    owner's set)."""
    other = uuid.uuid4()
    rid = await _insert_active()
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=_owner_sees(ADDED)):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(
                f"/{rid}", json={"device_ids": [str(DEVICE), str(ADDED), str(other)]}
            )
    assert resp.status_code == 403
    await _assert_device_set_untouched(rid, inventory)


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_add_when_the_owners_visibility_cannot_be_read_is_503_and_changes_nothing(
    make_client, inventory, role
):
    """Fail closed: inventory cannot answer the owner's visibility, so the add is
    refused with fixed text and nothing changes."""
    from app.routers.reservations import VisibleDevicesUnavailable

    rid = await _insert_active()
    unavailable = AsyncMock(side_effect=VisibleDevicesUnavailable("status 503"))
    fetch_devices = AsyncMock(return_value=[])
    with (
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=unavailable),
        patch(f"{SVC}._fetch_devices", new=fetch_devices),
    ):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(f"/{rid}", json={"device_ids": [str(DEVICE), str(ADDED)]})
    assert resp.status_code == 503
    assert resp.json() == {
        "detail": (
            "Could not verify the reservation owner's device access; the reservation was "
            "not changed. Retry the request."
        )
    }
    fetch_devices.assert_not_called()
    await _assert_device_set_untouched(rid, inventory)


@pytest.mark.parametrize("role", ADMIN_ROLES)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"device_ids": [str(DEVICE)]}, id="same-set"),
        pytest.param({"purpose": "admin rewrite"}, id="no-device-ids"),
    ],
)
async def test_admin_patch_that_adds_no_device_never_reads_the_owners_visibility(
    make_client, inventory, owner_role, role, body
):
    """Nothing added, nothing judged: the lookup is not asked, so an outage of it
    cannot refuse the edit."""
    from app.routers.reservations import VisibleDevicesUnavailable

    rid = await _insert_active()
    lookup = AsyncMock(side_effect=VisibleDevicesUnavailable("status 503"))
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(f"/{rid}", json=body)
    assert resp.status_code == 200, resp.text
    lookup.assert_not_called()
    owner_role.assert_not_called()


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_adding_to_their_own_reservation_is_not_judged_by_an_owner_lookup(
    make_client, inventory, owner_role, role
):
    """An admin's or superadmin's own reservation behaves as before: their add is not
    sent to the owner lookup, which here could not answer."""
    from app.routers.reservations import VisibleDevicesUnavailable

    rid = await _insert_active()
    lookup = AsyncMock(side_effect=VisibleDevicesUnavailable("status 503"))
    owner_admin = {"sub": str(OWNER), "username": "owner", "role": role}
    fetch_devices, fetch_best_effort = _devices_answer()
    with (
        fetch_devices,
        fetch_best_effort,
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup),
    ):
        async with make_client(owner_admin) as client:
            resp = await client.patch(f"/{rid}", json={"device_ids": [str(DEVICE), str(ADDED)]})
    assert resp.status_code == 200, resp.text
    assert {str(d) for d in (await _row(rid)).device_ids} == {str(DEVICE), str(ADDED)}
    lookup.assert_not_called()
    owner_role.assert_not_called()


async def test_update_reservation_with_no_owner_reader_refuses_an_admins_add():
    """The service fails closed when no owner-visibility reader is passed: an admin's
    add to another user's reservation is refused, never judged as visible."""
    from app.schemas.reservation import ReservationUpdate
    from app.services.reservation_service import (
        OwnerVisibilityUnavailable,
        update_reservation,
    )

    rid = await _insert_active()
    async with TestSessionLocal() as s:
        with pytest.raises(OwnerVisibilityUnavailable):
            await update_reservation(
                s,
                rid,
                uuid.uuid4(),
                ReservationUpdate(device_ids=[DEVICE, ADDED]),
                token="fake-token",
                is_admin=True,
            )
    assert {str(d) for d in (await _row(rid)).device_ids} == {str(DEVICE)}


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_patch_of_another_users_pending_reservation_applies(
    make_client, inventory, role
):
    rid = await _insert(ReservationStatus.PENDING)
    async with make_client(_payload(role)) as client:
        resp = await client.patch(f"/{rid}", json={"purpose": "admin rewrite"})
    assert resp.status_code == 200, resp.text
    assert (await _row(rid)).purpose == "admin rewrite"


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_patch_keeps_the_owners_status_rule(make_client, inventory, role):
    """An admin edits in the statuses the owner may, no more: a COMPLETED row
    answers the owner's own 400 and nothing changes."""
    rid = await _insert(ReservationStatus.COMPLETED)
    async with make_client(_payload(role)) as client:
        resp = await client.patch(f"/{rid}", json={"purpose": "admin rewrite"})
    assert resp.status_code == 400
    assert resp.json() == {"detail": "Cannot update a COMPLETED reservation"}
    row = await _row(rid)
    assert row.purpose == "owner purpose"
    assert row.modified_by is None
    assert await _outbox_count() == 0


async def test_non_owner_user_patch_is_404_and_changes_nothing(make_client, inventory):
    rid = await _insert_active()
    async with make_client(_payload("user")) as client:
        resp = await client.patch(f"/{rid}", json={"purpose": "user rewrite"})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}
    await _assert_untouched(rid, inventory)


async def test_owner_patch_still_succeeds(make_client, inventory):
    """Control: the same PATCH from the owner lands, records the owner, and its
    event names the owner, as before issue #2164."""
    rid = await _insert_active()
    owner = {"sub": str(OWNER), "username": "owner", "role": "user"}
    async with make_client(owner) as client:
        resp = await client.patch(f"/{rid}", json={"purpose": "owner rewrite"})
    assert resp.status_code == 200
    row = await _row(rid)
    assert row.purpose == "owner rewrite"
    assert row.modified_by == OWNER
    (event,) = await _events()
    assert event.payload["user_id"] == str(OWNER)


# --- PUT /{id}/release: the owner or an admin (RES-RELEASE-1, issue #2164) ---


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_release_of_another_users_reservation_completes_it_and_tells_the_owner(
    make_client, inventory, role
):
    rid = await _insert_active()
    caller = _payload(role)
    async with make_client(caller) as client:
        resp = await client.put(f"/{rid}/release")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "COMPLETED"
    row = await _row(rid)
    assert row.status == ReservationStatus.COMPLETED
    assert row.user_id == OWNER
    assert row.modified_by == uuid.UUID(caller["sub"])
    (event,) = await _events()
    assert event.subject == "herd.reservations.completed"
    assert event.payload["user_id"] == str(OWNER)


async def test_non_owner_user_release_is_404_and_changes_nothing(make_client, inventory):
    rid = await _insert_active()
    async with make_client(_payload("user")) as client:
        resp = await client.put(f"/{rid}/release")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}
    await _assert_untouched(rid, inventory)


async def test_owner_release_still_succeeds(make_client, inventory):
    rid = await _insert_active()
    owner = {"sub": str(OWNER), "username": "owner", "role": "user"}
    async with make_client(owner) as client:
        resp = await client.put(f"/{rid}/release")
    assert resp.status_code == 200
    row = await _row(rid)
    assert row.status == ReservationStatus.COMPLETED
    assert row.modified_by == OWNER
    (event,) = await _events()
    assert event.payload["user_id"] == str(OWNER)


# --- DELETE /{id}: unchanged, through the same loader ---


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_cancel_of_another_users_reservation_records_the_admin(
    make_client, inventory, role
):
    rid = await _insert_active()
    caller = _payload(role)
    async with make_client(caller) as client:
        resp = await client.delete(f"/{rid}")
    assert resp.status_code == 204
    row = await _row(rid)
    assert row.status == ReservationStatus.CANCELLED
    assert row.cancelled_by == uuid.UUID(caller["sub"])
    (event,) = await _events()
    assert event.payload["user_id"] == str(OWNER)


async def test_non_owner_user_cancel_is_404_and_changes_nothing(make_client, inventory):
    rid = await _insert_active()
    async with make_client(_payload("user")) as client:
        resp = await client.delete(f"/{rid}")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}
    await _assert_untouched(rid, inventory)
