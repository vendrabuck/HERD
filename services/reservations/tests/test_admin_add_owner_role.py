"""An admin's add to another user's reservation reads the OWNER's role first (RES-PATCH-7,
issue #2164).

An owner who is an active admin or superadmin sees every device by role, so a device
another admin adds to their reservation is not judged and their visibility is not
read. Any other owner is judged by their visibility. The role is read from auth's
`GET /internal/admins` (active admins and superadmins) with the internal token; a read
that cannot be answered refuses the add with RES-PATCH-7's 503 and changes nothing.

The auth answer is faked under httpx (respx), so the real `_owner_is_admin` runs; the
visibility lookup and the device reads are patched.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import VisibleDevicesUnavailable
from app.services.reservation_service import OwnerVisibilityUnavailable, _owner_is_admin
from sqlalchemy import select

from tests._harness import TestSessionLocal

SVC = "app.services.reservation_service"
ROUTER = "app.routers.reservations"
TOKEN = "role-read-internal-token"
ADMINS_URL = f"{settings.auth_service_url}/internal/admins"
DEVICE = uuid.uuid4()
OUTSIDE_EVERY_GROUP = uuid.uuid4()
ADMIN_ROLES = ["admin", "superadmin"]
OWNER_CANNOT_SEE = (
    "The reservation's owner does not have access to one or more of the devices being added"
)
UNAVAILABLE = (
    "Could not verify the reservation owner's device access; the reservation was not "
    "changed. Retry the request."
)


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)


@pytest.fixture
def auth():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def _device(device_id) -> dict:
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
    }


@pytest.fixture
def devices():
    """The device reads of an add, answering every id; the visibility lookup, which
    must never be the deciding read for an admin owner, answers the stored device."""

    async def fetch(ids, token):
        return [_device(d) for d in ids]

    visibility = AsyncMock(return_value={str(DEVICE)})
    statuses = AsyncMock()
    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(
            f"{SVC}._fetch_devices_best_effort",
            new=AsyncMock(side_effect=lambda ids: [_device(d) for d in ids]),
        ),
        patch(f"{SVC}._update_device_statuses", new=statuses),
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=visibility),
    ):
        yield visibility, statuses


async def _insert(owner: uuid.UUID) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=owner,
                owner_name="owner",
                device_ids=[DEVICE],
                topology_type=TopologyType.PHYSICAL,
                purpose="owner purpose",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=2),
                status=ReservationStatus.ACTIVE,
            )
        )
        await s.commit()
    return rid


async def _row(rid) -> Reservation:
    async with TestSessionLocal() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _outbox_count() -> int:
    async with TestSessionLocal() as s:
        return len((await s.execute(select(OutboxEvent))).scalars().all())


def _admin() -> dict:
    return {"sub": str(uuid.uuid4()), "username": "plain-admin", "role": "admin"}


async def _add(make_client, rid, caller=None):
    async with make_client(caller or _admin()) as client:
        return await client.patch(
            f"/{rid}", json={"device_ids": [str(DEVICE), str(OUTSIDE_EVERY_GROUP)]}
        )


@pytest.mark.parametrize("owner_role", ADMIN_ROLES)
async def test_a_plain_admin_adds_to_an_admin_owners_reservation_a_device_outside_every_group(
    make_client, auth, devices, owner_role
):
    """The owner (a superadmin, or another admin) is in auth's admin list: the add
    lands, the role is read once, and the owner's group visibility is never read."""
    visibility, statuses = devices
    owner = uuid.uuid4()
    admins = auth.get(ADMINS_URL).mock(
        return_value=httpx.Response(200, json=[str(uuid.uuid4()), str(owner)])
    )
    rid = await _insert(owner)
    resp = await _add(make_client, rid)
    assert resp.status_code == 200, resp.text
    assert {str(d) for d in (await _row(rid)).device_ids} == {
        str(DEVICE),
        str(OUTSIDE_EVERY_GROUP),
    }
    assert admins.call_count == 1
    assert admins.calls[0].request.headers["X-Internal-Token"] == TOKEN
    assert "authorization" not in admins.calls[0].request.headers
    visibility.assert_not_called()
    statuses.assert_awaited()


async def test_a_regular_owner_is_judged_by_their_groups_after_the_role_read(
    make_client, auth, devices
):
    """The owner is not in the admin list: the role is read once, then their
    visibility once, and the device outside it is refused with nothing changed."""
    visibility, statuses = devices
    owner = uuid.uuid4()
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[str(uuid.uuid4())]))
    rid = await _insert(owner)
    resp = await _add(make_client, rid)
    assert (resp.status_code, resp.json()) == (403, {"detail": OWNER_CANNOT_SEE})
    assert admins.call_count == 1
    visibility.assert_awaited_once_with(owner, "fake-token")
    assert {str(d) for d in (await _row(rid)).device_ids} == {str(DEVICE)}
    assert await _outbox_count() == 0
    statuses.assert_not_called()


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.Response(503, json={"detail": "down"}), id="503"),
        pytest.param(httpx.Response(200, json={"admins": []}), id="not-a-list"),
        pytest.param(httpx.Response(200, json=["not-a-uuid"]), id="not-ids"),
        pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
        pytest.param(httpx.ConnectError("refused"), id="transport"),
    ],
)
async def test_an_unreadable_role_refuses_the_add_with_503_and_changes_nothing(
    make_client, auth, devices, answer
):
    visibility, statuses = devices
    if isinstance(answer, Exception):
        auth.get(ADMINS_URL).mock(side_effect=answer)
    else:
        auth.get(ADMINS_URL).mock(return_value=answer)
    rid = await _insert(uuid.uuid4())
    resp = await _add(make_client, rid)
    assert (resp.status_code, resp.json()) == (503, {"detail": UNAVAILABLE})
    visibility.assert_not_called()
    statuses.assert_not_called()
    row = await _row(rid)
    assert {str(d) for d in row.device_ids} == {str(DEVICE)}
    assert row.modified_by is None
    assert await _outbox_count() == 0


async def test_no_internal_token_refuses_the_add_with_503_and_asks_nothing(
    make_client, auth, devices, monkeypatch
):
    visibility, _ = devices
    monkeypatch.setattr(settings, "internal_api_token", "")
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[]))
    rid = await _insert(uuid.uuid4())
    resp = await _add(make_client, rid)
    assert (resp.status_code, resp.json()) == (503, {"detail": UNAVAILABLE})
    assert admins.call_count == 0
    visibility.assert_not_called()


@pytest.mark.parametrize("caller_role", ADMIN_ROLES)
async def test_no_role_read_when_nothing_is_added_or_the_reservation_is_the_callers(
    make_client, auth, devices, caller_role
):
    """Nothing added, or the caller's own reservation: no upstream read at all."""
    visibility, _ = devices
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(503))
    other = await _insert(uuid.uuid4())
    async with make_client({**_admin(), "role": caller_role}) as client:
        same_set = await client.patch(f"/{other}", json={"device_ids": [str(DEVICE)]})
        purpose = await client.patch(f"/{other}", json={"purpose": "admin rewrite"})
    caller = uuid.uuid4()
    own = await _insert(caller)
    mine = await _add(make_client, own, {"sub": str(caller), "username": "a", "role": caller_role})
    assert [same_set.status_code, purpose.status_code, mine.status_code] == [200, 200, 200]
    assert admins.call_count == 0
    visibility.assert_not_called()


async def test_owner_is_admin_reads_the_list_and_raises_when_it_cannot(auth):
    owner = uuid.uuid4()
    auth.get(ADMINS_URL).mock(
        side_effect=[
            httpx.Response(200, json=[str(owner)]),
            httpx.Response(200, json=[]),
            httpx.Response(500),
        ]
    )
    assert await _owner_is_admin(owner) is True
    assert await _owner_is_admin(owner) is False
    with pytest.raises(OwnerVisibilityUnavailable):
        await _owner_is_admin(owner)


async def test_an_admin_owner_is_not_judged_even_when_the_visibility_lookup_is_down(
    make_client, auth, devices
):
    """The role answers first: an admin owner's add never depends on the visibility
    lookup, which here could not answer."""
    visibility, _ = devices
    visibility.side_effect = VisibleDevicesUnavailable("status 503")
    owner = uuid.uuid4()
    auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[str(owner)]))
    rid = await _insert(owner)
    resp = await _add(make_client, rid)
    assert resp.status_code == 200, resp.text
    visibility.assert_not_called()
