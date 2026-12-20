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


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_admin_device_patch_of_another_users_active_reservation_holds_the_added_device(
    make_client, inventory, role
):
    rid = await _insert_active()

    async def fetch(ids, token):
        return [_device(uuid.UUID(str(d))) for d in ids]

    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(
            f"{SVC}._fetch_devices_best_effort",
            new=AsyncMock(side_effect=lambda ids: [_device(uuid.UUID(str(d))) for d in ids]),
        ),
    ):
        async with make_client(_payload(role)) as client:
            resp = await client.patch(f"/{rid}", json={"device_ids": [str(DEVICE), str(ADDED)]})
    assert resp.status_code == 200, resp.text
    assert {str(d) for d in (await _row(rid)).device_ids} == {str(DEVICE), str(ADDED)}
    # The added device is held for the owner's reservation, as on the owner's edit.
    assert [(list(map(str, c.args[0])), c.args[1]) for c in inventory.call_args_list] == [
        ([str(ADDED)], "RESERVED")
    ]
    (event,) = await _events()
    assert event.payload["user_id"] == str(OWNER)
    assert event.payload["added_device_ids"] == [str(ADDED)]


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
