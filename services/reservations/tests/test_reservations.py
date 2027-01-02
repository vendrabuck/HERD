"""
Reservations service tests.
The inventory service HTTP calls are mocked with respx.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.main import app
from app.models.owed_release import OwedRelease
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ProvisionResultRequest
from app.services.reporting_service import _fetch_transit_devices as _real_fetch_transit_devices
from app.services.reservation_service import TopologyDeviceNotMember, TopologyRoutingIntentInvalid
from app.services.upstream_failure import unreachable
from fastapi import FastAPI
from fastapi.routing import RouteContext
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.enums import TopologyType
from herd_common.reservation_names import ReservationNamesRequest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from tests._harness import (
    TestSessionLocal,
    answer_the_read_of_a_release,
    override_bearer,
    override_get_db,
)
from tests._route_table import otherwise_valid_request, path_segments, routes_where

USER_ID = str(uuid.uuid4())
OTHER_USER_ID = str(uuid.uuid4())
DEVICE_A = str(uuid.uuid4())
DEVICE_B = str(uuid.uuid4())
DEVICE_CLOUD = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _inventory_answers_the_release(monkeypatch):
    answer_the_read_of_a_release(monkeypatch)


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW, START, END
    NOW = datetime.now(timezone.utc)
    # Immediate ("start now") window: start_time within the start-grace of now, so
    # create provisions immediately (status ACTIVE) rather than scheduling PENDING.
    START = NOW.isoformat()
    END = (NOW + timedelta(hours=3)).isoformat()


def override_auth():
    return {"sub": USER_ID, "username": "testuser", "role": "user"}


def override_auth_other():
    return {"sub": OTHER_USER_ID, "username": "otheruser", "role": "user"}


@pytest.fixture(autouse=True)
def _the_topology_of_every_booking_stays():
    """Cabling says so, once the row is stored (RES-TOPO-10). What it says otherwise, and when
    it is asked, is in test_booked_revision.py."""
    with patch("app.services.reservation_service.require_stored_topology", new=AsyncMock()):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def other_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_other
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


MOCK_TEMPLATE_ID = str(uuid.uuid4())


def make_device_response(
    device_id: str, topology_type: str = "PHYSICAL", exclusive: bool = True
) -> dict:
    return {
        "id": device_id,
        "name": f"device-{device_id[:8]}",
        "template_id": MOCK_TEMPLATE_ID,
        "template_name": "Firewall",
        "template_icon": None,
        "topology_type": topology_type,
        "status": "AVAILABLE",
        "field_data": {},
        "exclusive": exclusive,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }


async def _create_test_reservation(client, device_ids=None, **overrides):
    """Helper: creates a reservation with mocked external calls."""
    if device_ids is None:
        device_ids = [DEVICE_A]
    topo = overrides.pop("topology_type", "PHYSICAL")
    devices = [make_device_response(did, topo) for did in device_ids]
    body = {
        "device_ids": device_ids,
        "purpose": "Test lab setup",
        "start_time": START,
        "end_time": END,
        **overrides,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    return resp


@pytest.mark.asyncio
async def test_create_reservation(client):
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(
                return_value=[
                    make_device_response(DEVICE_A, "PHYSICAL"),
                    make_device_response(DEVICE_B, "PHYSICAL"),
                ]
            ),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A, DEVICE_B],
                "purpose": "Test lab setup",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["topology_type"] == "PHYSICAL"
    assert data["status"] == "ACTIVE"
    assert data["owner_name"] == "testuser"
    assert len(data["device_ids"]) == 2


@pytest.mark.asyncio
async def test_mixed_topology_type_rejected(client):
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(
            return_value=[
                make_device_response(DEVICE_A, "PHYSICAL"),
                make_device_response(DEVICE_CLOUD, "CLOUD"),
            ]
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A, DEVICE_CLOUD],
                "purpose": "Mixed",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 422
    assert "topology" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_conflict_detection(client):
    # First reservation succeeds
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp1 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp1.status_code == 201

    # Second reservation for same device in overlapping window conflicts
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
    ):
        resp2 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp2.status_code == 409


@pytest.mark.asyncio
async def test_list_reservations(client):
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        await client.post(
            "/",
            json={"device_ids": [DEVICE_A], "start_time": START, "end_time": END},
        )
    resp = await client.get("/")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["items"]) == 1
    assert data["total"] == 1
    assert data["skip"] == 0
    assert data["limit"] == 50


@pytest.mark.asyncio
async def test_cancel_reservation(client):
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        create_resp = await client.post(
            "/",
            json={"device_ids": [DEVICE_A], "start_time": START, "end_time": END},
        )
    reservation_id = create_resp.json()["id"]
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        del_resp = await client.delete(f"/{reservation_id}")
    assert del_resp.status_code == 204


# --- Admin list-all and cancel-any (issue #340) ---


async def _seed_owned_reservation(owner_id: str, device_ids=None) -> str:
    """Insert an ACTIVE reservation owned by owner_id directly (bypasses auth)."""
    if device_ids is None:
        device_ids = [str(uuid.uuid4())]
    async with TestSessionLocal() as db:
        res = Reservation(
            user_id=uuid.UUID(owner_id),
            device_ids=device_ids,
            topology_type=TopologyType.PHYSICAL,
            purpose="seeded",
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
            status=ReservationStatus.ACTIVE,
        )
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return str(res.id)


@pytest.mark.asyncio
async def test_list_all_true_forbidden_for_non_admin(client):
    resp = await client.get("/?all=true")
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Only admins can list all reservations"


# The shared admin_client fixture authenticates as USER_ID with role "admin".
ADMIN_ID = USER_ID


@pytest.mark.asyncio
async def test_list_all_true_admin_sees_every_user(admin_client):
    await _seed_owned_reservation(ADMIN_ID)
    await _seed_owned_reservation(OTHER_USER_ID)
    # all=true: the admin sees both users' reservations.
    resp = await admin_client.get("/?all=true")
    assert resp.status_code == 200
    assert resp.json()["total"] == 2
    # Default (no all): the admin's own scoped view sees only its own row.
    own = await admin_client.get("/")
    assert own.status_code == 200
    assert own.json()["total"] == 1


@pytest.mark.asyncio
async def test_admin_cancel_any_records_cancelled_by(admin_client):
    res_id = await _seed_owned_reservation(OTHER_USER_ID)
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await admin_client.delete(f"/{res_id}")
    assert resp.status_code == 204
    async with TestSessionLocal() as db:
        row = await db.get(Reservation, uuid.UUID(res_id))
        assert row.status == ReservationStatus.CANCELLED
        # The acting admin (USER_ID) is recorded; the owner is unchanged.
        assert str(row.cancelled_by) == ADMIN_ID
        assert str(row.user_id) == OTHER_USER_ID


@pytest.mark.asyncio
async def test_non_admin_cannot_cancel_other_users_reservation(other_client):
    res_id = await _seed_owned_reservation(USER_ID)
    resp = await other_client.delete(f"/{res_id}")
    assert resp.status_code == 404
    async with TestSessionLocal() as db:
        row = await db.get(Reservation, uuid.UUID(res_id))
        assert row.status == ReservationStatus.ACTIVE
        assert row.cancelled_by is None


# --- List sorting (issue #844) ---
# sort_by/sort_dir on GET /: an explicit allowlist (start_time, end_time, status,
# purpose_category, user_id, created_at), each direction, a stable id tiebreak, an
# unchanged default, and visibility (the owner filter / all-gate) resolved before
# ordering. Every seed here inserts directly against the test session (bypassing
# the create-reservation API and its side effects), mirroring
# _seed_owned_reservation above, so each row's sort-relevant fields land exactly
# where the test sets them.


async def _seed_sortable_reservation(
    owner_id: str,
    *,
    start_time: datetime,
    end_time: datetime,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    purpose_category: str | None = None,
    created_at: datetime | None = None,
) -> str:
    async with TestSessionLocal() as db:
        res = Reservation(
            user_id=uuid.UUID(owner_id),
            device_ids=[str(uuid.uuid4())],
            topology_type=TopologyType.PHYSICAL,
            purpose="seeded-for-sort",
            purpose_category=purpose_category,
            start_time=start_time,
            end_time=end_time,
            status=status,
        )
        if created_at is not None:
            res.created_at = created_at
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return str(res.id)


@pytest.mark.asyncio
async def test_sort_default_matches_todays_ordering(client):
    """No sort_by/sort_dir given: newest created_at first, same as before #844."""
    first_id = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=2),
    )
    second_id = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=1),
    )
    resp = await client.get("/")
    assert resp.status_code == 200
    ids = [item["id"] for item in resp.json()["items"]]
    assert ids == [second_id, first_id]

    # Explicit sort_by=created_at&sort_dir=desc reproduces the same order: the
    # default is not just an accident of insertion order.
    explicit = await client.get("/?sort_by=created_at&sort_dir=desc")
    assert [item["id"] for item in explicit.json()["items"]] == ids


@pytest.mark.asyncio
async def test_sort_start_time_both_directions(client):
    r1 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1)
    )
    r2 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW + timedelta(hours=2), end_time=NOW + timedelta(hours=3)
    )
    r3 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW + timedelta(hours=4), end_time=NOW + timedelta(hours=5)
    )
    r4 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW + timedelta(hours=6), end_time=NOW + timedelta(hours=7)
    )
    asc = await client.get("/?sort_by=start_time&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == [r1, r2, r3, r4]
    desc = await client.get("/?sort_by=start_time&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == [r4, r3, r2, r1]


@pytest.mark.asyncio
async def test_sort_end_time_both_directions(client):
    r1 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1)
    )
    r2 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=2)
    )
    r3 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=3)
    )
    r4 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=4)
    )
    asc = await client.get("/?sort_by=end_time&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == [r1, r2, r3, r4]
    desc = await client.get("/?sort_by=end_time&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == [r4, r3, r2, r1]


@pytest.mark.asyncio
async def test_sort_status_both_directions(client):
    # Alphabetical by the enum's stored name: ACTIVE < CANCELLED < COMPLETED < FAILED.
    r_active = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), status=ReservationStatus.ACTIVE
    )
    r_cancelled = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        status=ReservationStatus.CANCELLED,
    )
    r_completed = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        status=ReservationStatus.COMPLETED,
    )
    r_failed = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), status=ReservationStatus.FAILED
    )
    asc = await client.get("/?sort_by=status&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == [
        r_active,
        r_cancelled,
        r_completed,
        r_failed,
    ]
    desc = await client.get("/?sort_by=status&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == [
        r_failed,
        r_completed,
        r_cancelled,
        r_active,
    ]


@pytest.mark.asyncio
async def test_sort_purpose_category_both_directions(client):
    r1 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), purpose_category="alpha"
    )
    r2 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), purpose_category="bravo"
    )
    r3 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), purpose_category="charlie"
    )
    r4 = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1), purpose_category="delta"
    )
    asc = await client.get("/?sort_by=purpose_category&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == [r1, r2, r3, r4]
    desc = await client.get("/?sort_by=purpose_category&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == [r4, r3, r2, r1]


@pytest.mark.asyncio
async def test_sort_user_id_both_directions_admin_all(admin_client):
    # Four distinct owners; only visible together under all=true as an admin.
    owners = sorted([str(uuid.uuid4()) for _ in range(4)])
    ids = []
    for owner in owners:
        ids.append(
            await _seed_sortable_reservation(
                owner, start_time=NOW, end_time=NOW + timedelta(hours=1)
            )
        )
    asc = await admin_client.get("/?all=true&sort_by=user_id&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == ids
    desc = await admin_client.get("/?all=true&sort_by=user_id&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == list(reversed(ids))


@pytest.mark.asyncio
async def test_sort_created_at_both_directions(client):
    r1 = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=4),
    )
    r2 = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=3),
    )
    r3 = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=2),
    )
    r4 = await _seed_sortable_reservation(
        USER_ID,
        start_time=NOW,
        end_time=NOW + timedelta(hours=1),
        created_at=NOW - timedelta(hours=1),
    )
    asc = await client.get("/?sort_by=created_at&sort_dir=asc")
    assert [item["id"] for item in asc.json()["items"]] == [r1, r2, r3, r4]
    desc = await client.get("/?sort_by=created_at&sort_dir=desc")
    assert [item["id"] for item in desc.json()["items"]] == [r4, r3, r2, r1]


@pytest.mark.asyncio
async def test_sort_unknown_sort_by_is_422(client):
    resp = await client.get("/?sort_by=not_a_field")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_sort_unknown_sort_dir_is_422(client):
    resp = await client.get("/?sort_dir=sideways")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_sort_non_admin_user_id_desc_sees_only_own_rows(client):
    """Sorting by a field the caller cannot see across must not leak other rows.

    A non-admin sorting by user_id desc still only sees their own reservations
    (the owner filter runs before ORDER BY), never another user's, even though
    user_id is itself the sort key.
    """
    own_id = await _seed_sortable_reservation(
        USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1)
    )
    await _seed_sortable_reservation(
        OTHER_USER_ID, start_time=NOW, end_time=NOW + timedelta(hours=1)
    )
    resp = await client.get("/?sort_by=user_id&sort_dir=desc")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert [item["id"] for item in data["items"]] == [own_id]


@pytest.mark.asyncio
async def test_sort_tiebreak_keeps_pagination_stable(admin_client):
    """Four rows tie on the sort field; pagination must still be gap-free and
    duplicate-free across pages, which only a secondary key (id) guarantees.
    """
    ids = sorted(
        [
            await _seed_sortable_reservation(
                ADMIN_ID,
                start_time=NOW,
                end_time=NOW + timedelta(hours=1),
                status=ReservationStatus.ACTIVE,
            )
            for _ in range(4)
        ]
    )
    page1 = await admin_client.get("/?sort_by=status&sort_dir=asc&skip=0&limit=2")
    page2 = await admin_client.get("/?sort_by=status&sort_dir=asc&skip=2&limit=2")
    page1_ids = [item["id"] for item in page1.json()["items"]]
    page2_ids = [item["id"] for item in page2.json()["items"]]
    assert len(page1_ids) == 2
    assert len(page2_ids) == 2
    assert set(page1_ids).isdisjoint(page2_ids)
    assert page1_ids + page2_ids == ids


@pytest.mark.asyncio
async def test_sort_pagination_disjoint_and_ordered(client):
    """Pagination with an explicit sort still yields disjoint, correctly ordered pages."""
    ids = [
        await _seed_sortable_reservation(
            USER_ID, start_time=NOW + timedelta(hours=i), end_time=NOW + timedelta(hours=i + 1)
        )
        for i in range(5)
    ]
    page1 = await client.get("/?sort_by=start_time&sort_dir=asc&skip=0&limit=2")
    page2 = await client.get("/?sort_by=start_time&sort_dir=asc&skip=2&limit=2")
    page3 = await client.get("/?sort_by=start_time&sort_dir=asc&skip=4&limit=2")
    page1_ids = [item["id"] for item in page1.json()["items"]]
    page2_ids = [item["id"] for item in page2.json()["items"]]
    page3_ids = [item["id"] for item in page3.json()["items"]]
    assert page1_ids == ids[0:2]
    assert page2_ids == ids[2:4]
    assert page3_ids == ids[4:5]
    all_ids = page1_ids + page2_ids + page3_ids
    assert len(all_ids) == len(set(all_ids)) == 5


# --- GET single reservation ---


@pytest.mark.asyncio
async def test_get_reservation(client):
    create_resp = await _create_test_reservation(client, [DEVICE_A, DEVICE_B])
    assert create_resp.status_code == 201
    reservation_id = create_resp.json()["id"]
    resp = await client.get(f"/{reservation_id}")
    assert resp.status_code == 200
    assert resp.json()["id"] == reservation_id
    assert resp.json()["purpose"] == "Test lab setup"


@pytest.mark.asyncio
async def test_get_reservation_not_found(client):
    resp = await client.get(f"/{uuid.uuid4()}")
    assert resp.status_code == 404


# --- Internal status endpoint (apply scheduler gate) ---


INTERNAL_TOKEN = "internal-test-token"


async def _insert_reservation_row(
    *,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    start_offset: timedelta = timedelta(minutes=-30),
    end_offset: timedelta = timedelta(hours=1),
    topology_id: uuid.UUID | None = None,
    user_id: str = USER_ID,
    device_ids: tuple[str, ...] = (DEVICE_A,),
    purpose: str | None = "internal-status-test",
) -> str:
    """Insert a reservation row directly, bypassing the create router.

    Lets each test pin status + window precisely without invoking the inventory
    mocks that `_create_test_reservation` requires. The owner and device set are
    parameters so a lookup test can seed a reservation that must NOT match
    (another owner, another device) beside the one that must (#1529).
    """
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as session:
        session.add(
            Reservation(
                id=rid,
                user_id=uuid.UUID(user_id),
                owner_name="testuser",
                device_ids=list(device_ids),
                topology_id=topology_id,
                topology_type=TopologyType.PHYSICAL,
                purpose=purpose,
                start_time=now + start_offset,
                end_time=now + end_offset,
                status=status,
            )
        )
        await session.commit()
    return str(rid)


@pytest.fixture
async def internal_client(monkeypatch):
    """Client without JWT overrides; uses X-Internal-Token instead."""
    monkeypatch.setattr("app.routers.reservations.settings.internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_internal_status_active(internal_client):
    rid = await _insert_reservation_row(status=ReservationStatus.ACTIVE)
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == rid
    assert data["status"] == "ACTIVE"
    assert data["is_active"] is True


@pytest.mark.asyncio
async def test_internal_status_cancelled_is_not_active(internal_client):
    rid = await _insert_reservation_row(status=ReservationStatus.CANCELLED)
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False


@pytest.mark.asyncio
async def test_internal_status_outside_window_is_not_active(internal_client):
    # Status ACTIVE but start_time still in the future.
    rid = await _insert_reservation_row(
        status=ReservationStatus.ACTIVE,
        start_offset=timedelta(hours=2),
        end_offset=timedelta(hours=4),
    )
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False


async def _set_purpose_state(rid: str, *, requested: bool, suggested: bool) -> None:
    async with TestSessionLocal() as session:
        row = await session.get(Reservation, uuid.UUID(rid))
        row.purpose_classify_requested_at = datetime.now(timezone.utc) if requested else None
        row.purpose_suggestion = {"top_category": "testing"} if suggested else None
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "suggested", "pending"),
    [
        (False, False, False),
        (True, False, True),
        (True, True, False),
        (False, True, False),
    ],
)
async def test_internal_status_reports_purpose_classification_pending(
    internal_client, requested, suggested, pending
):
    """Issue #1039: pending means requested and no suggestion yet."""
    rid = await _insert_reservation_row(status=ReservationStatus.COMPLETED)
    await _set_purpose_state(rid, requested=requested, suggested=suggested)
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    assert resp.json()["purpose_classification_pending"] is pending


async def _set_purpose_attempts(rid: str, attempts: int) -> None:
    async with TestSessionLocal() as session:
        row = await session.get(Reservation, uuid.UUID(rid))
        row.purpose_classify_attempts = attempts
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(("attempts_below_cap", "pending"), [(1, True), (0, False), (-1, False)])
async def test_internal_status_pending_is_false_once_the_attempt_cap_is_reached(
    internal_client, monkeypatch, attempts_below_cap, pending
):
    """Issue #1067: a requested row with no suggestion is pending only while the
    sweep can still classify it (attempts below purpose_classify_max_attempts, the
    sweep's own filter). At or over the cap the sweep never selects it again, so it
    is reported not pending and the idle transcript sweeper may release it."""
    from app.config import settings

    monkeypatch.setattr(settings, "purpose_classify_max_attempts", 3)
    rid = await _insert_reservation_row(status=ReservationStatus.COMPLETED)
    await _set_purpose_state(rid, requested=True, suggested=False)
    await _set_purpose_attempts(rid, 3 - attempts_below_cap)
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    assert resp.json()["purpose_classification_pending"] is pending


@pytest.mark.asyncio
async def test_internal_status_pending_again_after_backfill_resets_a_capped_row(
    internal_client, monkeypatch
):
    """Issue #1067: the admin backfill resets a capped row's attempts, which makes
    the sweep select it again, so the row reads pending again."""
    from app.config import settings
    from app.services.purpose_service import backfill_purpose_classification

    monkeypatch.setattr(settings, "purpose_classify_max_attempts", 3)
    rid = await _insert_reservation_row(status=ReservationStatus.COMPLETED)
    await _set_purpose_state(rid, requested=True, suggested=False)
    await _set_purpose_attempts(rid, 3)

    async def _pending() -> bool:
        resp = await internal_client.get(
            f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
        )
        assert resp.status_code == 200
        return resp.json()["purpose_classification_pending"]

    assert await _pending() is False
    async with TestSessionLocal() as session:
        assert await backfill_purpose_classification(session) == 1
    assert await _pending() is True


@pytest.mark.asyncio
async def test_internal_status_bad_token_rejected(internal_client):
    rid = await _insert_reservation_row()
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": "wrong-token"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_internal_by_topology_returns_matching_reservation(internal_client):
    """The by-topology lookup returns reservations on that topology, unfiltered."""
    topo = uuid.uuid4()
    rid = await _insert_reservation_row(status=ReservationStatus.ACTIVE, topology_id=topo)
    resp = await internal_client.get(
        f"/internal/by-topology/{topo}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["id"] == rid
    assert items[0]["topology_id"] == str(topo)
    assert items[0]["status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_internal_by_topology_empty_for_unrelated_topology(internal_client):
    """A topology with no reservations returns an empty list."""
    await _insert_reservation_row(topology_id=uuid.uuid4())
    other_topo = uuid.uuid4()
    resp = await internal_client.get(
        f"/internal/by-topology/{other_topo}",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_internal_by_topology_bad_token_rejected(internal_client):
    topo = uuid.uuid4()
    await _insert_reservation_row(topology_id=topo)
    resp = await internal_client.get(
        f"/internal/by-topology/{topo}", headers={"X-Internal-Token": "wrong-token"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_internal_by_device_returns_matching_reservation(internal_client):
    """The by-device lookup returns reservations containing that device, unfiltered.

    Issue #337: inventory's config-version restore guard uses this endpoint the
    same way cabling's topology-restore guard uses /internal/by-topology.
    """
    rid = await _insert_reservation_row(status=ReservationStatus.ACTIVE)
    resp = await internal_client.get(
        f"/internal/by-device/{DEVICE_A}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["id"] == rid
    assert items[0]["device_id"] == DEVICE_A
    assert items[0]["status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_internal_by_device_empty_for_unrelated_device(internal_client):
    """A device with no reservations returns an empty list."""
    await _insert_reservation_row()
    other_device = str(uuid.uuid4())
    resp = await internal_client.get(
        f"/internal/by-device/{other_device}",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_internal_by_device_bad_token_rejected(internal_client):
    await _insert_reservation_row()
    resp = await internal_client.get(
        f"/internal/by-device/{DEVICE_A}", headers={"X-Internal-Token": "wrong-token"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_internal_names_answers_what_names_each_reservation_and_who_may_read_it(
    internal_client,
):
    """Issue #2153: the read behind a notification's and a refusal's names, whoever owns
    the rows; the purpose is already one bounded line, and an unknown id is left out."""
    plain = await _insert_reservation_row(purpose="Core\nsoak")
    long = await _insert_reservation_row(purpose="p" * 2000)
    blank = await _insert_reservation_row(purpose=None)
    unasked = await _insert_reservation_row(purpose="unasked")
    resp = await internal_client.post(
        "/internal/names",
        json={"reservation_ids": [plain, long, blank, plain, str(uuid.uuid4())]},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    rows = {r["id"]: r for r in resp.json()}
    assert {rid: r["purpose"] for rid, r in rows.items()} == {
        plain: "Core soak",
        long: "p" * 117 + "...",
        blank: None,
    }
    assert unasked not in resp.text
    async with TestSessionLocal() as db:
        stored = await db.get(Reservation, uuid.UUID(plain))
        assert rows[plain] == {
            "id": plain,
            "user_id": str(stored.user_id),
            "owner_name": stored.owner_name or "",
            "purpose": "Core soak",
            "device_ids": [str(d) for d in stored.device_ids],
        }
        assert rows[plain]["device_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[], ["r1"], [str(uuid.uuid4()) for _ in range(101)]])
async def test_internal_names_refuses_no_ids_too_many_and_a_malformed_one(internal_client, ids):
    resp = await internal_client.post(
        "/internal/names",
        json={"reservation_ids": ids},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_internal_status_missing_token_rejected(internal_client):
    rid = await _insert_reservation_row()
    resp = await internal_client.get(f"/internal/{rid}")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_internal_status_not_found(internal_client):
    resp = await internal_client.get(
        f"/internal/{uuid.uuid4()}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_internal_status_no_collision_with_user_get(internal_client):
    """/internal/{id} must not be shadowed by /{reservation_id} catch-all."""
    rid = await _insert_reservation_row()
    resp = await internal_client.get(
        f"/internal/{rid}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    # If routing matched /{reservation_id}, we'd get 401/403 from JWT dep, not 200.
    assert resp.status_code == 200
    assert "is_active" in resp.json()


# --- /internal/active endpoint (Stage 3: widened ACL for AI write tools) ---


@pytest.mark.asyncio
async def test_internal_active_owner_with_device_returns_true(internal_client):
    await _insert_reservation_row(status=ReservationStatus.ACTIVE)
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": True}


@pytest.mark.asyncio
async def test_internal_active_non_owner_returns_false(internal_client):
    await _insert_reservation_row(status=ReservationStatus.ACTIVE)
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": OTHER_USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": False}


@pytest.mark.asyncio
async def test_internal_active_owner_wrong_device_returns_false(internal_client):
    await _insert_reservation_row(status=ReservationStatus.ACTIVE)
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": USER_ID, "device_id": DEVICE_B},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": False}


@pytest.mark.asyncio
async def test_internal_active_outside_window_returns_false(internal_client):
    # ACTIVE status but window in the future.
    await _insert_reservation_row(
        status=ReservationStatus.ACTIVE,
        start_offset=timedelta(hours=2),
        end_offset=timedelta(hours=4),
    )
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": False}


@pytest.mark.asyncio
async def test_internal_active_cancelled_returns_false(internal_client):
    await _insert_reservation_row(status=ReservationStatus.CANCELLED)
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": False}


@pytest.mark.asyncio
async def test_internal_active_bad_token_rejected(internal_client):
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": "wrong"},
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_internal_active_missing_token_rejected(internal_client):
    resp = await internal_client.get(
        "/internal/active",
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_internal_active_no_collision_with_int_status_path(internal_client):
    """/internal/active must NOT be captured by /internal/{reservation_id}."""
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": USER_ID, "device_id": DEVICE_A},
    )
    # If /internal/{id} captured it, FastAPI would 422 on "active" not being a UUID,
    # before even reaching the handler. We get a 200 with our own schema body.
    assert resp.status_code == 200
    assert "owns_active" in resp.json()


# --- Device lookups answer only from the reservation holding the device (#1529) ---
#
# RES-INTERNAL-3, -4, and -5 each test membership with an EXISTS over
# reservation_devices that must be correlated to the outer reservation. Without
# the correlation, a reservation that passes the lookup's other filters matches
# as soon as ANY reservation holds the queried device, so every test below seeds
# two reservations, both in window and ACTIVE unless the by-device test sets
# another status: USER_ID holds only DEVICE_A and OTHER_USER_ID holds only
# DEVICE_B. Each device is then queried, and the answer must come from its
# holder alone.

HOLDER = {DEVICE_A: USER_ID, DEVICE_B: OTHER_USER_ID}
QUERIED_DEVICE = pytest.mark.parametrize(
    "device_id", [DEVICE_A, DEVICE_B], ids=["device_a", "device_b"]
)


async def _seed_one_holder_per_device(
    status: ReservationStatus = ReservationStatus.ACTIVE,
) -> dict[str, str]:
    """Seed one reservation per device in HOLDER; map each device to its row's id."""
    return {
        device: await _insert_reservation_row(status=status, user_id=owner, device_ids=(device,))
        for device, owner in HOLDER.items()
    }


@pytest.mark.asyncio
@QUERIED_DEVICE
@pytest.mark.parametrize("user_id", [USER_ID, OTHER_USER_ID], ids=["user", "other_user"])
async def test_internal_active_answers_only_from_the_users_reservation_holding_the_device(
    internal_client, device_id, user_id
):
    """RES-INTERNAL-3: each user owns an ACTIVE in-window reservation, but only one
    of them holds the queried device; the other user's answer is false."""
    await _seed_one_holder_per_device()
    resp = await internal_client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": user_id, "device_id": device_id},
    )
    assert resp.status_code == 200
    assert resp.json() == {"owns_active": HOLDER[device_id] == user_id}


@pytest.mark.asyncio
@QUERIED_DEVICE
async def test_active_users_lists_only_the_owner_of_the_reservation_holding_the_device(
    internal_client, device_id
):
    """RES-INTERNAL-4: the owner of an ACTIVE in-window reservation on another
    device is not a holder of the queried one."""
    await _seed_one_holder_per_device()
    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": device_id},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == [HOLDER[device_id]]


@pytest.mark.asyncio
@QUERIED_DEVICE
@pytest.mark.parametrize("status", list(ReservationStatus), ids=lambda s: s.value)
async def test_internal_by_device_returns_only_the_reservation_holding_the_device(
    internal_client, device_id, status
):
    """RES-INTERNAL-5: by-device returns the reservation holding the device in every
    status, and never a reservation in that same status on another device."""
    rids = await _seed_one_holder_per_device(status)
    resp = await internal_client.get(
        f"/internal/by-device/{device_id}", headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    items = resp.json()
    assert [item["id"] for item in items] == [rids[device_id]]
    assert items[0]["user_id"] == HOLDER[device_id]
    assert items[0]["device_id"] == device_id
    assert items[0]["status"] == status.value


# --- owns_active and active-users: the status and the window, enumerated (#1529) ---
#
# RES-INTERNAL-3 and -4 answer only from an ACTIVE reservation whose window
# contains now. The row under test is USER_ID's on DEVICE_A, in the status and
# window each case sets. Beside it OTHER_USER_ID holds DEVICE_A through an ACTIVE
# reservation in window. That row must match for active-users and for owns_active
# asked as OTHER_USER_ID; for owns_active asked as USER_ID it must NOT match, and
# it differs from a matching row only in its owner. Either way the row under test
# is decided by its own status or window alone. "ended" is a reservation still ACTIVE
# after its end (the sweep has not completed it yet); a released one is
# COMPLETED with its window unchanged, which the status cases cover. Each bound
# is missed by a minute, never at the boundary instant.

WINDOWS = {
    "current": (timedelta(minutes=-30), timedelta(hours=1)),
    "ended": (timedelta(hours=-2), timedelta(minutes=-1)),
    "not_started": (timedelta(minutes=1), timedelta(hours=2)),
}
EVERY_STATUS = pytest.mark.parametrize("status", list(ReservationStatus), ids=lambda s: s.value)
EVERY_WINDOW = pytest.mark.parametrize("window", list(WINDOWS))


async def _seed_row_under_test_beside_a_holder(
    *, status: ReservationStatus = ReservationStatus.ACTIVE, window: str = "current"
) -> None:
    start_offset, end_offset = WINDOWS[window]
    await _insert_reservation_row(
        status=status,
        start_offset=start_offset,
        end_offset=end_offset,
        user_id=USER_ID,
        device_ids=(DEVICE_A,),
    )
    await _insert_reservation_row(user_id=OTHER_USER_ID, device_ids=(DEVICE_A,))


async def _owns_active(client: AsyncClient, user_id: str) -> dict:
    resp = await client.get(
        "/internal/active",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        params={"user_id": user_id, "device_id": DEVICE_A},
    )
    assert resp.status_code == 200
    return resp.json()


async def _active_users(client: AsyncClient) -> list[str]:
    resp = await client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    return sorted(resp.json())


@pytest.mark.asyncio
@EVERY_STATUS
async def test_internal_active_is_true_only_for_an_active_reservation(internal_client, status):
    await _seed_row_under_test_beside_a_holder(status=status)
    assert await _owns_active(internal_client, USER_ID) == {
        "owns_active": status is ReservationStatus.ACTIVE
    }
    assert await _owns_active(internal_client, OTHER_USER_ID) == {"owns_active": True}


@pytest.mark.asyncio
@EVERY_WINDOW
async def test_internal_active_is_true_only_while_the_window_contains_now(internal_client, window):
    await _seed_row_under_test_beside_a_holder(window=window)
    assert await _owns_active(internal_client, USER_ID) == {"owns_active": window == "current"}
    assert await _owns_active(internal_client, OTHER_USER_ID) == {"owns_active": True}


@pytest.mark.asyncio
@EVERY_STATUS
async def test_active_users_lists_only_owners_of_active_reservations(internal_client, status):
    await _seed_row_under_test_beside_a_holder(status=status)
    expected = [OTHER_USER_ID] + ([USER_ID] if status is ReservationStatus.ACTIVE else [])
    assert await _active_users(internal_client) == sorted(expected)


@pytest.mark.asyncio
@EVERY_WINDOW
async def test_active_users_lists_only_owners_whose_window_contains_now(internal_client, window):
    await _seed_row_under_test_beside_a_holder(window=window)
    expected = [OTHER_USER_ID] + ([USER_ID] if window == "current" else [])
    assert await _active_users(internal_client) == sorted(expected)


# --- RES-INTERNAL-1 on every internal route (#1529) ---
#
# The routes are read from the app through FastAPI's iter_route_contexts, which
# flattens included routers: every route with a path segment equal to "internal",
# for each method it declares except HEAD and OPTIONS. A new internal route is
# covered without editing this section only when its path and query parameters
# are all required UUIDs and its body model, if any, is in INTERNAL_BODIES; any
# other parameter fails both tests with a message naming what to add, and so does
# an unknown body model. Each request is otherwise valid, so the token is the
# only thing wrong, and the token is checked before any lookup, so no row is
# needed.
#
# Limits: a route whose path has no "internal" segment is not read, however it is
# guarded; a mounted sub-application is not read (iter_route_contexts does not
# descend into a Mount, and an entry without methods is skipped); HEAD and OPTIONS
# are not requested; a header, cookie, or dependency the route needs besides the
# token is not supplied, so such a route fails on the error list rather than
# with a hint.

INTERNAL_BODIES = {
    ProvisionResultRequest: {"succeeded": True, "device_ids": [], "error": None},
    ReservationNamesRequest: {"reservation_ids": [str(uuid.uuid4())]},
}
KNOWN_INTERNAL_ROUTES = {
    ("GET", "/internal/{reservation_id}"),
    ("GET", "/internal/active"),
    ("GET", "/internal/active-users"),
    ("GET", "/internal/held-devices"),
    ("GET", "/internal/by-topology/{topology_id}"),
    ("GET", "/internal/by-device/{device_id}"),
    ("POST", "/internal/names"),
    ("POST", "/internal/{reservation_id}/provision-result"),
}


def _is_internal_path(path: str) -> bool:
    return "internal" in path_segments(path)


def _internal_routes(routes=None) -> list[tuple[str, RouteContext]]:
    """(method, route) for every internal route of `routes` (the app's by default)."""
    return routes_where(_is_internal_path, routes)


EVERY_INTERNAL_ROUTE = pytest.mark.parametrize(
    ("method", "route"),
    _internal_routes(),
    ids=[f"{method} {route.path}" for method, route in _internal_routes()],
)


def _otherwise_valid_request(route: RouteContext) -> dict:
    """The URL, query, and body that pass validation for `route`."""
    return otherwise_valid_request(
        route,
        bodies=INTERNAL_BODIES,
        bodies_name="INTERNAL_BODIES",
        where="_otherwise_valid_request in services/reservations/tests/test_reservations.py",
    )


def test_internal_routes_are_read_from_the_app():
    """The derived list is not vacuous: it holds every route in the spec's table."""
    derived = {(method, route.path) for method, route in _internal_routes()}
    assert KNOWN_INTERNAL_ROUTES <= derived


def test_internal_routes_match_a_segment_and_skip_head_and_mounts():
    """The selection rules in the block comment, on a small app of their edge cases."""
    probe = FastAPI()

    @probe.api_route("/internal/x", methods=["GET", "HEAD"])
    async def internal_x():
        return {}

    @probe.get("/x/{item_id}/internal-notes")
    async def notes(item_id: uuid.UUID):
        return {}

    probe.mount("/internal/sub", FastAPI())
    assert [(m, r.path) for m, r in _internal_routes(probe.routes)] == [("GET", "/internal/x")]


@pytest.mark.asyncio
@EVERY_INTERNAL_ROUTE
async def test_every_internal_route_answers_422_without_the_token_header(
    internal_client, method, route
):
    resp = await internal_client.request(method, **_otherwise_valid_request(route))
    assert resp.status_code == 422
    errors = resp.json()["detail"]
    assert all({"loc", "msg", "type"} <= error.keys() for error in errors)
    assert [(error["loc"], error["type"]) for error in errors] == [
        (["header", "x-internal-token"], "missing")
    ]


@pytest.mark.asyncio
@EVERY_INTERNAL_ROUTE
async def test_every_internal_route_answers_403_to_a_wrong_token(internal_client, method, route):
    resp = await internal_client.request(
        method, headers={"X-Internal-Token": "wrong-token"}, **_otherwise_valid_request(route)
    )
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


# --- Cancel edge cases ---


@pytest.mark.asyncio
async def test_cancel_reservation_not_found(client):
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await client.delete(f"/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_cancel_already_cancelled(client):
    create_resp = await _create_test_reservation(client)
    assert create_resp.status_code == 201
    reservation_id = create_resp.json()["id"]
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        first = await client.delete(f"/{reservation_id}")
        assert first.status_code == 204
        second = await client.delete(f"/{reservation_id}")
        assert second.status_code == 204


# --- Release tests ---


@pytest.mark.asyncio
async def test_release_reservation(client):
    create_resp = await _create_test_reservation(client)
    assert create_resp.status_code == 201
    reservation_id = create_resp.json()["id"]
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await client.put(f"/{reservation_id}/release")
    assert resp.status_code == 200
    assert resp.json()["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_release_reservation_not_found(client):
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await client.put(f"/{uuid.uuid4()}/release")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_release_non_active_reservation(client):
    """Cancel, then try to release; should return reservation unchanged (still CANCELLED)."""
    create_resp = await _create_test_reservation(client)
    assert create_resp.status_code == 201
    reservation_id = create_resp.json()["id"]
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        await client.delete(f"/{reservation_id}")
        resp = await client.put(f"/{reservation_id}/release")
    assert resp.status_code == 200
    assert resp.json()["status"] == "CANCELLED"


# --- Device not available ---


@pytest.mark.asyncio
async def test_device_not_available(client):
    """Reservation creation should fail if a device is not AVAILABLE."""
    reserved_device = make_device_response(DEVICE_A, "PHYSICAL")
    reserved_device["status"] = "RESERVED"
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[reserved_device]),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "Test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 422
    assert "not available" in resp.json()["detail"].lower()


# --- Validation tests ---


@pytest.mark.asyncio
async def test_create_reservation_empty_device_ids(client):
    resp = await client.post(
        "/",
        json={
            "device_ids": [],
            "purpose": "Test",
            "start_time": START,
            "end_time": END,
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_reservation_end_before_start(client):
    resp = await client.post(
        "/",
        json={
            "device_ids": [DEVICE_A],
            "purpose": "Test",
            "start_time": END,
            "end_time": START,
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_reservation_end_equals_start(client):
    resp = await client.post(
        "/",
        json={
            "device_ids": [DEVICE_A],
            "purpose": "Test",
            "start_time": START,
            "end_time": START,
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_reservation_invalid_device_id(client):
    resp = await client.post(
        "/",
        json={
            "device_ids": ["not-a-uuid"],
            "purpose": "Test",
            "start_time": START,
            "end_time": END,
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_reservation_rejects_past_start(client):
    """A start_time well past the grace window is rejected with 422."""
    past_start = (NOW - timedelta(hours=2)).isoformat()
    resp = await client.post(
        "/",
        json={
            "device_ids": [DEVICE_A],
            "purpose": "Test",
            "start_time": past_start,
            "end_time": END,
        },
    )
    assert resp.status_code == 422
    assert "past" in resp.json()["detail"][0]["msg"].lower()


@pytest.mark.asyncio
async def test_create_reservation_allows_start_within_grace(client):
    """A start_time a few seconds in the past (clock skew / 'start now') is
    allowed: it is within the default grace window."""
    near_start = (NOW - timedelta(seconds=5)).isoformat()
    near_end = (NOW + timedelta(hours=1)).isoformat()
    resp = await _create_test_reservation(client, start_time=near_start, end_time=near_end)
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_reservation_rejects_overlong_duration(client):
    """A window longer than the max-duration cap (default 30 days) is rejected."""
    long_start = (NOW + timedelta(hours=1)).isoformat()
    long_end = (NOW + timedelta(days=31)).isoformat()
    resp = await client.post(
        "/",
        json={
            "device_ids": [DEVICE_A],
            "purpose": "Test",
            "start_time": long_start,
            "end_time": long_end,
        },
    )
    assert resp.status_code == 422
    assert "duration" in resp.json()["detail"][0]["msg"].lower()


@pytest.mark.asyncio
async def test_create_reservation_allows_long_but_capped_duration(client):
    """A window at the long end but under the cap (e.g. 29 days) is allowed."""
    long_start = (NOW + timedelta(hours=1)).isoformat()
    long_end = (NOW + timedelta(days=29)).isoformat()
    resp = await _create_test_reservation(client, start_time=long_start, end_time=long_end)
    assert resp.status_code == 201


# --- Conflict edge cases ---


@pytest.mark.asyncio
async def test_adjacent_reservations_allowed(client):
    """Reservation B starts exactly when A ends; no conflict (half-open interval)."""
    a_start = START
    a_end = END
    resp_a = await _create_test_reservation(client, [DEVICE_A], start_time=a_start, end_time=a_end)
    assert resp_a.status_code == 201
    # B starts exactly at A's end
    b_start = a_end
    b_end = (NOW + timedelta(hours=5)).isoformat()
    resp_b = await _create_test_reservation(client, [DEVICE_A], start_time=b_start, end_time=b_end)
    assert resp_b.status_code == 201


@pytest.mark.asyncio
async def test_no_conflict_with_cancelled_reservation(client):
    """Cancel reservation A, then rebook same device and window; expect 201."""
    resp_a = await _create_test_reservation(client, [DEVICE_A])
    assert resp_a.status_code == 201
    reservation_id = resp_a.json()["id"]
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        await client.delete(f"/{reservation_id}")
    resp_b = await _create_test_reservation(client, [DEVICE_A])
    assert resp_b.status_code == 201


@pytest.mark.asyncio
async def test_conflict_then_cancel_then_rebook(client):
    """Create A, attempt overlapping B (409), cancel A, create B again (201)."""
    resp_a = await _create_test_reservation(client, [DEVICE_A])
    assert resp_a.status_code == 201
    reservation_id = resp_a.json()["id"]
    # Overlapping B should conflict
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
    ):
        resp_conflict = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "Overlapping",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp_conflict.status_code == 409
    # Cancel A
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        await client.delete(f"/{reservation_id}")
    # Now B should succeed
    resp_b = await _create_test_reservation(client, [DEVICE_A])
    assert resp_b.status_code == 201


# --- User isolation tests ---


@pytest.mark.asyncio
async def test_user_b_cannot_list_user_a_reservations(client):
    """Other user's list should not include user A's reservations."""
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    # Switch to other user
    app.dependency_overrides[get_current_user_payload] = override_auth_other
    list_resp = await client.get("/")
    assert list_resp.status_code == 200
    assert list_resp.json()["items"] == []
    assert list_resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_user_b_cannot_get_user_a_reservation(client):
    """Other user cannot GET a reservation they did not create."""
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    reservation_id = resp.json()["id"]
    # Switch to other user
    app.dependency_overrides[get_current_user_payload] = override_auth_other
    get_resp = await client.get(f"/{reservation_id}")
    assert get_resp.status_code == 404


@pytest.mark.asyncio
async def test_user_b_cannot_cancel_user_a_reservation(client):
    """Other user cannot cancel a reservation they did not create."""
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    reservation_id = resp.json()["id"]
    # Switch to other user
    app.dependency_overrides[get_current_user_payload] = override_auth_other
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        del_resp = await client.delete(f"/{reservation_id}")
    assert del_resp.status_code == 404


@pytest.mark.asyncio
async def test_user_b_cannot_release_user_a_reservation(client):
    """Other user cannot release a reservation they did not create."""
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    reservation_id = resp.json()["id"]
    # Switch to other user
    app.dependency_overrides[get_current_user_payload] = override_auth_other
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        rel_resp = await client.put(f"/{reservation_id}/release")
    assert rel_resp.status_code == 404


@pytest.mark.asyncio
async def test_inventory_unreachable_returns_503(client):
    """When _fetch_devices raises RuntimeError, the endpoint returns 503."""
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(side_effect=RuntimeError("Connection refused")),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "Test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 503


# --- Exclusive flag tests ---


DEVICE_SHARED = str(uuid.uuid4())


@pytest.mark.asyncio
async def test_non_exclusive_device_no_conflict(client):
    """Two overlapping reservations with non-exclusive device both succeed."""
    shared_device = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp1 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "First",
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp1.status_code == 201

    # Second overlapping reservation should also succeed
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp2 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "Second",
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp2.status_code == 201


@pytest.mark.asyncio
async def test_exclusive_device_still_conflicts(client):
    """Two overlapping reservations with exclusive device still returns 409."""
    exclusive_device = make_device_response(DEVICE_A, "PHYSICAL", exclusive=True)
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[exclusive_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp1 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "First",
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp1.status_code == 201

    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[exclusive_device]),
    ):
        resp2 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "Second",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp2.status_code == 409


@pytest.mark.asyncio
async def test_mixed_exclusive_non_exclusive(client):
    """Reservation with both exclusive and non-exclusive devices;
    conflict only on the exclusive device."""
    shared_device = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    exclusive_device = make_device_response(DEVICE_B, "PHYSICAL", exclusive=True)

    # First reservation with both devices
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared_device, exclusive_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp1 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED, DEVICE_B],
                "purpose": "First",
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp1.status_code == 201

    # Second reservation with only the shared device should succeed
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp2 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "Second",
                "start_time": START,
                "end_time": END,
            },
        )
        assert resp2.status_code == 201

    # Third reservation with the exclusive device should conflict
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[exclusive_device]),
    ):
        resp3 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_B],
                "purpose": "Third",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp3.status_code == 409


@pytest.mark.asyncio
async def test_create_reservation_duplicate_device_ids(client):
    """device_ids=[A, A] behavior."""
    device = make_device_response(DEVICE_A, "PHYSICAL")
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A, DEVICE_A],
                "purpose": "Dupe test",
                "start_time": START,
                "end_time": END,
            },
        )
    # Either succeeds with deduplication or fails with validation
    assert resp.status_code in (201, 422)


@pytest.mark.asyncio
async def test_create_reservation_exact_time_overlap(client):
    """Identical start/end on exclusive device returns 409."""
    resp1 = await _create_test_reservation(client, [DEVICE_A])
    assert resp1.status_code == 201
    with patch(
        "app.services.reservation_service._fetch_devices",
        new=AsyncMock(return_value=[make_device_response(DEVICE_A, "PHYSICAL")]),
    ):
        resp2 = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "Exact overlap",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp2.status_code == 409


@pytest.mark.asyncio
async def test_create_reservation_purpose_none(client):
    """purpose omitted accepted."""
    resp = await _create_test_reservation(client, [DEVICE_A], purpose=None)
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_reservation_purpose_empty_string(client):
    """purpose="" accepted."""
    resp = await _create_test_reservation(client, [DEVICE_A], purpose="")
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_release_pending_reservation(client):
    """Release on PENDING does nothing (only works on ACTIVE)."""
    # Insert PENDING reservation directly via DB since create always sets ACTIVE
    from app.models.reservation import Reservation, ReservationStatus

    res_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        res = Reservation(
            id=res_id,
            user_id=uuid.UUID(USER_ID),
            device_ids=[DEVICE_A],
            topology_type="PHYSICAL",
            purpose="pending test",
            start_time=datetime.fromisoformat(START),
            end_time=datetime.fromisoformat(END),
            status=ReservationStatus.PENDING,
        )
        session.add(res)
        await session.commit()
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await client.put(f"/{res_id}/release")
    assert resp.status_code == 200
    assert resp.json()["status"] == "PENDING"


@pytest.mark.asyncio
async def test_cancel_completed_reservation(client):
    """Cancel on COMPLETED is idempotent."""
    from app.models.reservation import Reservation, ReservationStatus

    res_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        res = Reservation(
            id=res_id,
            user_id=uuid.UUID(USER_ID),
            device_ids=[DEVICE_A],
            topology_type="PHYSICAL",
            purpose="completed test",
            start_time=datetime.fromisoformat(START),
            end_time=datetime.fromisoformat(END),
            status=ReservationStatus.COMPLETED,
        )
        session.add(res)
        await session.commit()
    with patch(
        "app.services.reservation_service._update_device_statuses",
        new=AsyncMock(),
    ):
        resp = await client.delete(f"/{res_id}")
    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_list_reservations_empty(client):
    """No reservations returns 200 + empty paginated response."""
    resp = await client.get("/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["items"] == []
    assert data["total"] == 0


@pytest.mark.asyncio
async def test_list_reservations_ordering(client):
    """Newest first (needs sleep(1.1) for SQLite timestamp resolution)."""
    import asyncio

    resp1 = await _create_test_reservation(client, [DEVICE_A])
    assert resp1.status_code == 201
    await asyncio.sleep(1.1)
    resp2 = await _create_test_reservation(
        client,
        [DEVICE_B],
        start_time=(NOW + timedelta(hours=5)).isoformat(),
        end_time=(NOW + timedelta(hours=7)).isoformat(),
    )
    assert resp2.status_code == 201
    second_id = resp2.json()["id"]
    list_resp = await client.get("/")
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    assert len(items) == 2
    assert list_resp.json()["total"] == 2
    # Most recently created should be first
    assert items[0]["id"] == second_id


@pytest.mark.asyncio
async def test_create_reservation_single_device(client):
    """Single device_id works."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    assert len(resp.json()["device_ids"]) == 1


@pytest.mark.asyncio
async def test_reservation_response_has_timestamps(client):
    """created_at present in response."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    data = resp.json()
    assert "created_at" in data
    assert data["created_at"] is not None


@pytest.mark.asyncio
async def test_create_reservation_with_topology_id(client):
    """topology_id is stored and returned when provided."""
    topo_id = str(uuid.uuid4())
    resp = await _create_test_reservation(client, [DEVICE_A], topology_id=topo_id)
    assert resp.status_code == 201
    data = resp.json()
    assert data["topology_id"] == topo_id


@pytest.mark.asyncio
async def test_create_reservation_without_topology_id(client):
    """topology_id defaults to null when omitted."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    assert resp.json()["topology_id"] is None


@pytest.mark.asyncio
async def test_topology_id_returned_on_get(client):
    """GET single reservation includes topology_id."""
    topo_id = str(uuid.uuid4())
    create_resp = await _create_test_reservation(client, [DEVICE_A], topology_id=topo_id)
    assert create_resp.status_code == 201
    reservation_id = create_resp.json()["id"]
    resp = await client.get(f"/{reservation_id}")
    assert resp.status_code == 200
    assert resp.json()["topology_id"] == topo_id


@pytest.mark.asyncio
async def test_create_reservation_blocked_by_invalid_topology(client):
    """A topology with unreachable edges is rejected at 422."""
    topo_id = str(uuid.uuid4())
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    body = {
        "device_ids": [DEVICE_A],
        "topology_id": topo_id,
        "purpose": "Cross-fabric",
        "start_time": START,
        "end_time": END,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(side_effect=ValueError("Topology has unreachable edges")),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 422
    assert "unreachable" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_create_reservation_blocked_by_invalid_routing_intent(client):
    """S8 review fix, round 2: a routes-only (or combined) failure is answered
    with the structured 422 topology_routing_intent_invalid detail shape,
    carrying the raw invalid_routes list."""
    topo_id = str(uuid.uuid4())
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    body = {
        "device_ids": [DEVICE_A],
        "topology_id": topo_id,
        "purpose": "Bad routing intent",
        "start_time": START,
        "end_time": END,
    }
    raw_invalid_routes = [
        {
            "node_id": "n0",
            "device_id": str(uuid.uuid4()),
            "index": 0,
            "reason": "l3_bad_destination",
        }
    ]
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(
                side_effect=TopologyRoutingIntentInvalid(
                    raw_invalid_routes,
                    "Topology has invalid routing intent: n0[0] (l3_bad_destination)",
                )
            ),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "topology_routing_intent_invalid"
    assert detail["invalid_routes"] == raw_invalid_routes
    assert "l3_bad_destination" in detail["message"]


@pytest.mark.asyncio
async def test_create_reservation_blocked_by_topology_device_not_member(client):
    """A topology naming a device outside device_ids is rejected at 422 with the
    pinned topology_device_not_member detail shape (issue #701 phase 2)."""
    topo_id = str(uuid.uuid4())
    foreign = str(uuid.uuid4())
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    body = {
        "device_ids": [DEVICE_A],
        "topology_id": topo_id,
        "purpose": "Foreign device",
        "start_time": START,
        "end_time": END,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(side_effect=TopologyDeviceNotMember([foreign])),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "topology_device_not_member",
        "device_ids": [foreign],
    }


@pytest.mark.asyncio
async def test_create_reservation_cabling_unreachable_is_503(client):
    """A transport failure talking to cabling's validate/internal (issue #701
    phase 2's membership check rides the same call) fails closed at 503, never
    a permissive create."""
    topo_id = str(uuid.uuid4())
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    body = {
        "device_ids": [DEVICE_A],
        "topology_id": topo_id,
        "purpose": "Cabling down",
        "start_time": START,
        "end_time": END,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact cabling service: ConnectError"}


@pytest.mark.asyncio
async def test_create_reservation_validation_called_when_topology_present(client):
    """The cabling validation is invoked exactly once with the topology id."""
    topo_id = str(uuid.uuid4())
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    validate_mock = AsyncMock(return_value=None)
    body = {
        "device_ids": [DEVICE_A],
        "topology_id": topo_id,
        "start_time": START,
        "end_time": END,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=validate_mock,
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 201
    validate_mock.assert_awaited_once()
    args, _ = validate_mock.call_args
    assert str(args[0]) == topo_id


@pytest.mark.asyncio
async def test_create_reservation_validation_skipped_without_topology(client):
    """Reservations without a topology id never call the cabling validator."""
    devices = [make_device_response(DEVICE_A, "PHYSICAL")]
    validate_mock = AsyncMock(return_value=None)
    body = {
        "device_ids": [DEVICE_A],
        "start_time": START,
        "end_time": END,
    }
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=validate_mock,
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await client.post("/", json=body)
    assert resp.status_code == 201
    validate_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_name_in_list(client):
    """List reservations includes owner_name."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    list_resp = await client.get("/")
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["owner_name"] == "testuser"


@pytest.mark.asyncio
async def test_non_exclusive_device_status_not_changed(client):
    """Verify _update_device_statuses only called with exclusive device IDs."""
    shared_device = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    exclusive_device = make_device_response(DEVICE_A, "PHYSICAL", exclusive=True)
    mock_update = AsyncMock()

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared_device, exclusive_device]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED, DEVICE_A],
                "purpose": "Test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    # _update_device_statuses should have been called with only the exclusive device
    mock_update.assert_called_once()
    called_ids = mock_update.call_args[0][0]
    called_id_strs = [str(d) for d in called_ids]
    assert DEVICE_A in called_id_strs
    assert DEVICE_SHARED not in called_id_strs


# --- Calendar endpoint tests ---


@pytest.fixture
def calendar_visibility():
    """The non-admin calendar's visibility lookup answers with every test device.

    The calendar fails closed when the lookup cannot be answered (issue #1000), so
    a calendar test that is not about visibility must stub a real answer.
    """
    with patch(
        "app.routers.reservations._fetch_visible_device_ids_strict",
        new=AsyncMock(return_value={DEVICE_A, DEVICE_B, DEVICE_CLOUD}),
    ) as mock:
        yield mock


@pytest.mark.asyncio
async def test_calendar_returns_cross_user_reservations(client, other_client, calendar_visibility):
    """Calendar shows reservations from multiple users."""
    resp1 = await _create_test_reservation(client, [DEVICE_A])
    assert resp1.status_code == 201

    resp2 = await _create_test_reservation(
        other_client,
        [DEVICE_B],
        start_time=(NOW + timedelta(hours=2)).isoformat(),
        end_time=(NOW + timedelta(hours=4)).isoformat(),
    )
    assert resp2.status_code == 201

    range_start = NOW.isoformat()
    range_end = (NOW + timedelta(hours=5)).isoformat()
    cal_resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert cal_resp.status_code == 200
    items = cal_resp.json()
    assert len(items) == 2


@pytest.mark.asyncio
async def test_calendar_date_range_filter(client, calendar_visibility):
    """Only overlapping reservations returned."""
    # Reservation from hour 1 to 3
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201

    # Query range that does not overlap (hour 5 to 7)
    range_start = (NOW + timedelta(hours=5)).isoformat()
    range_end = (NOW + timedelta(hours=7)).isoformat()
    cal_resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert cal_resp.status_code == 200
    assert cal_resp.json() == []


@pytest.mark.asyncio
async def test_calendar_status_filter(client, calendar_visibility):
    """Filter by specific status."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    # Reservation is ACTIVE; filter for PENDING only
    range_start = NOW.isoformat()
    range_end = (NOW + timedelta(hours=5)).isoformat()
    cal_resp = await client.get(
        "/calendar",
        params={"range_start": range_start, "range_end": range_end, "status": "PENDING"},
    )
    assert cal_resp.status_code == 200
    assert cal_resp.json() == []

    # Filter for ACTIVE
    cal_resp2 = await client.get(
        "/calendar",
        params={"range_start": range_start, "range_end": range_end, "status": "ACTIVE"},
    )
    assert cal_resp2.status_code == 200
    assert len(cal_resp2.json()) == 1


@pytest.mark.asyncio
async def test_calendar_device_filter(client, calendar_visibility):
    """Filter by specific device_id."""
    resp_a = await _create_test_reservation(client, [DEVICE_A])
    assert resp_a.status_code == 201
    resp_b = await _create_test_reservation(
        client,
        [DEVICE_B],
        start_time=(NOW + timedelta(hours=5)).isoformat(),
        end_time=(NOW + timedelta(hours=7)).isoformat(),
    )
    assert resp_b.status_code == 201

    range_start = NOW.isoformat()
    range_end = (NOW + timedelta(hours=10)).isoformat()
    cal_resp = await client.get(
        "/calendar",
        params={"range_start": range_start, "range_end": range_end, "device_id": DEVICE_A},
    )
    assert cal_resp.status_code == 200
    items = cal_resp.json()
    assert len(items) == 1
    assert DEVICE_A in items[0]["device_ids"]


@pytest.mark.asyncio
async def test_calendar_requires_auth():
    """Unauthenticated request returns 401."""
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides.pop(get_current_user_payload, None)
    app.dependency_overrides.pop(bearer_scheme, None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get(
            "/calendar",
            params={
                "range_start": NOW.isoformat(),
                "range_end": (NOW + timedelta(hours=5)).isoformat(),
            },
        )
    app.dependency_overrides.clear()
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_calendar_requires_range_params(client):
    """Missing range params returns 422."""
    resp = await client.get("/calendar")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_calendar_span_over_max_rejected(client, calendar_visibility):
    """A window wider than calendar_max_span_days is rejected with 422
    (issue #315), instead of silently loading an unbounded result set."""
    from app.config import settings

    range_start = NOW.isoformat()
    range_end = (NOW + timedelta(days=settings.calendar_max_span_days + 1)).isoformat()
    resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert resp.status_code == 422
    assert str(settings.calendar_max_span_days) in resp.json()["detail"]


@pytest.mark.asyncio
async def test_calendar_span_at_max_succeeds(client, calendar_visibility):
    """A window just under (and at) calendar_max_span_days still succeeds."""
    from app.config import settings

    range_start = NOW.isoformat()
    range_end = (
        NOW + timedelta(days=settings.calendar_max_span_days) - timedelta(seconds=1)
    ).isoformat()
    resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_calendar_empty_range(client, calendar_visibility):
    """No reservations in range returns []."""
    range_start = (NOW + timedelta(days=30)).isoformat()
    range_end = (NOW + timedelta(days=31)).isoformat()
    cal_resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert cal_resp.status_code == 200
    assert cal_resp.json() == []


@pytest.mark.asyncio
async def test_calendar_boundary_exclusion(client, calendar_visibility):
    """Reservation ending exactly at range_start is excluded (half-open)."""
    # Reservation: hour 1 to hour 3
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201

    # Query starting exactly at reservation end_time
    range_start = (NOW + timedelta(hours=3)).isoformat()
    range_end = (NOW + timedelta(hours=5)).isoformat()
    cal_resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert cal_resp.status_code == 200
    assert cal_resp.json() == []


# --- Status update / exclusive flag deeper tests ---


@pytest.mark.asyncio
async def test_create_reservation_non_exclusive_skips_status_update(client):
    """Non-exclusive devices should not trigger _update_device_statuses."""
    shared = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "Shared only",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    mock_update.assert_not_called()


@pytest.mark.asyncio
async def test_create_reservation_mixed_exclusive_status_update(client):
    """Only exclusive device IDs are passed to _update_device_statuses."""
    shared = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    exclusive = make_device_response(DEVICE_B, "PHYSICAL", exclusive=True)
    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared, exclusive]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED, DEVICE_B],
                "purpose": "Mixed",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    mock_update.assert_called_once()
    called_ids = [str(d) for d in mock_update.call_args[0][0]]
    assert DEVICE_B in called_ids
    assert DEVICE_SHARED not in called_ids


@pytest.mark.asyncio
async def test_cancel_non_exclusive_skips_status_update(client):
    """Cancel with non-exclusive device skips status update for that device."""
    shared = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "Cancel test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    res_id = resp.json()["id"]
    mock_update.reset_mock()

    with (
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=[shared]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        cancel_resp = await client.delete(f"/{res_id}")
    assert cancel_resp.status_code == 204
    mock_update.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_leaves_a_device_it_cannot_read_owed(client):
    """When best-effort fetch returns per-device failures during cancel, no
    status is written for them and their release stays owed (RES-HOLD-13)."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=[RuntimeError("network error")]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        cancel_resp = await client.delete(f"/{res_id}")
    assert cancel_resp.status_code == 204
    mock_update.assert_not_called()
    async with TestSessionLocal() as db:
        owed = (await db.execute(select(OwedRelease.device_id))).scalars().all()
    assert [str(d) for d in owed] == [DEVICE_A]


@pytest.mark.asyncio
async def test_release_non_exclusive_skips_status_update(client):
    """Release with non-exclusive device skips status update for that device."""
    shared = make_device_response(DEVICE_SHARED, "PHYSICAL", exclusive=False)
    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[shared]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        resp = await client.post(
            "/",
            json={
                "device_ids": [DEVICE_SHARED],
                "purpose": "Release test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201
    res_id = resp.json()["id"]
    mock_update.reset_mock()

    with (
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=[shared]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        release_resp = await client.put(f"/{res_id}/release")
    assert release_resp.status_code == 200
    mock_update.assert_not_called()


@pytest.mark.asyncio
async def test_release_leaves_a_device_it_cannot_read_owed(client):
    """When best-effort fetch returns per-device failures during release, no
    status is written for them and their release stays owed (RES-HOLD-13)."""
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    mock_update = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=[RuntimeError("network error")]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update,
        ),
    ):
        release_resp = await client.put(f"/{res_id}/release")
    assert release_resp.status_code == 200
    mock_update.assert_not_called()
    async with TestSessionLocal() as db:
        owed = (await db.execute(select(OwedRelease.device_id))).scalars().all()
    assert [str(d) for d in owed] == [DEVICE_A]


@pytest.mark.asyncio
async def test_calendar_multiple_status_filter(client, calendar_visibility):
    """Calendar with multiple status params returns matching reservations."""
    from app.models.reservation import Reservation, ReservationStatus

    # Create ACTIVE reservation via API
    resp = await _create_test_reservation(client, [DEVICE_A])
    assert resp.status_code == 201

    # Insert PENDING reservation directly
    pending_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        res = Reservation(
            id=pending_id,
            user_id=uuid.UUID(USER_ID),
            device_ids=[DEVICE_B],
            topology_type="PHYSICAL",
            purpose="pending",
            start_time=datetime.fromisoformat(START),
            end_time=datetime.fromisoformat(END),
            status=ReservationStatus.PENDING,
        )
        session.add(res)
        await session.commit()

    range_start = NOW.isoformat()
    range_end = (NOW + timedelta(hours=5)).isoformat()
    cal_resp = await client.get(
        "/calendar",
        params={
            "range_start": range_start,
            "range_end": range_end,
            "status": ["ACTIVE", "PENDING"],
        },
    )
    assert cal_resp.status_code == 200
    items = cal_resp.json()
    statuses = {item["status"] for item in items}
    assert "ACTIVE" in statuses
    assert "PENDING" in statuses


# --- PATCH (update reservation) tests ---


@pytest.mark.asyncio
async def test_update_reservation_extend_end_time(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_end = (NOW + timedelta(hours=5)).isoformat()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"end_time": new_end})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["end_time"] is not None


@pytest.mark.asyncio
async def test_update_reservation_shorten_end_time(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_end = (NOW + timedelta(hours=2)).isoformat()
    patch_resp = await client.patch(f"/{res_id}", json={"end_time": new_end})
    assert patch_resp.status_code == 200


@pytest.mark.asyncio
async def test_update_reservation_purpose(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    patch_resp = await client.patch(f"/{res_id}", json={"purpose": "Updated purpose"})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["purpose"] == "Updated purpose"


@pytest.mark.asyncio
async def test_update_reservation_end_before_start_rejected(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    bad_end = (NOW - timedelta(hours=1)).isoformat()
    patch_resp = await client.patch(f"/{res_id}", json={"end_time": bad_end})
    assert patch_resp.status_code == 400


@pytest.mark.asyncio
async def test_update_completed_reservation_rejected(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    # Release it first (makes it COMPLETED)
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        await client.put(f"/{res_id}/release")

    patch_resp = await client.patch(f"/{res_id}", json={"purpose": "Nope"})
    assert patch_resp.status_code == 400


@pytest.mark.asyncio
async def test_update_reservation_not_found(client):
    fake_id = str(uuid.uuid4())
    patch_resp = await client.patch(f"/{fake_id}", json={"purpose": "x"})
    assert patch_resp.status_code == 404


@pytest.mark.asyncio
async def test_update_reservation_conflict_on_extension(client):
    # Create reservation A
    resp_a = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp_a.status_code == 201
    res_a_id = resp_a.json()["id"]

    # Create reservation B for same device in a later window
    later_start = (NOW + timedelta(hours=4)).isoformat()
    later_end = (NOW + timedelta(hours=6)).isoformat()
    resp_b = await _create_test_reservation(
        client,
        device_ids=[DEVICE_A],
        start_time=later_start,
        end_time=later_end,
    )
    assert resp_b.status_code == 201

    # Try to extend reservation A past reservation B start
    conflict_end = (NOW + timedelta(hours=5)).isoformat()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
    ):
        patch_resp = await client.patch(f"/{res_a_id}", json={"end_time": conflict_end})
    assert patch_resp.status_code == 409


# --- PATCH device_ids tests ---

DEVICE_C = str(uuid.uuid4())


@pytest.mark.asyncio
async def test_update_reservation_add_device(client):
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_ids = [DEVICE_A, DEVICE_B]
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(d) for d in new_ids]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": new_ids})
    assert patch_resp.status_code == 200
    assert len(patch_resp.json()["device_ids"]) == 2


@pytest.mark.asyncio
async def test_update_reservation_remove_device(client):
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A, DEVICE_B])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_ids = [DEVICE_A]
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": new_ids})
    assert patch_resp.status_code == 200
    assert len(patch_resp.json()["device_ids"]) == 1


@pytest.mark.asyncio
async def test_update_reservation_device_change_breaks_topology_rejected(client):
    """Changing the device set on a topology-bound reservation re-validates
    connectivity; an edit that strands an edge is rejected at 422."""
    topo_id = str(uuid.uuid4())
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A], topology_id=topo_id)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_ids = [DEVICE_A, DEVICE_B]
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(d) for d in new_ids]),
        ),
        patch(
            "app.services.reservation_service._validate_fork_connectivity",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=AsyncMock(side_effect=ValueError("Topology has unreachable edges")),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": new_ids})
    # The PATCH route maps a ValueError to 400 (the POST/create route uses 422).
    assert patch_resp.status_code == 400
    assert "unreachable" in patch_resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_update_reservation_device_change_valid_topology_succeeds(client):
    """A device change that keeps the topology connected passes re-validation
    and the validator is invoked once with the reservation's topology id (the
    reservation has no fork yet)."""
    topo_id = str(uuid.uuid4())
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A], topology_id=topo_id)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    new_ids = [DEVICE_A, DEVICE_B]
    validate_mock = AsyncMock(return_value=None)
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(d) for d in new_ids]),
        ),
        patch(
            "app.services.reservation_service._validate_fork_connectivity",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=validate_mock,
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": new_ids})
    assert patch_resp.status_code == 200
    assert len(patch_resp.json()["device_ids"]) == 2
    # check_routes=False (R11 review fix, ADR 0014 phase 1, issue #34): a
    # device-set PATCH judges only physical connectivity, never L3 routing intent.
    validate_mock.assert_awaited_once_with(
        uuid.UUID(topo_id),
        [uuid.UUID(d) for d in new_ids],
        check_routes=False,
        version_id=None,
        gone_is_nothing_to_judge=True,
    )


@pytest.mark.asyncio
async def test_update_reservation_device_change_no_topology_skips_validation(client):
    """A reservation without a topology does not re-validate connectivity on
    a device change (mirrors the create-path behavior)."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]
    assert resp.json()["topology_id"] is None

    new_ids = [DEVICE_A, DEVICE_B]
    validate_mock = AsyncMock(return_value=None)
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(d) for d in new_ids]),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=validate_mock,
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": new_ids})
    assert patch_resp.status_code == 200
    validate_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_reservation_empty_device_ids_rejected(client):
    resp = await _create_test_reservation(client)
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    patch_resp = await client.patch(f"/{res_id}", json={"device_ids": []})
    assert patch_resp.status_code == 422


@pytest.mark.asyncio
async def test_update_reservation_add_unavailable_device_rejected(client):
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    unavailable = make_device_response(DEVICE_B)
    unavailable["status"] = "RESERVED"

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A), unavailable]),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    assert patch_resp.status_code == 400
    assert "not available" in patch_resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_reservation_topology_mismatch_rejected(client):
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(
                return_value=[
                    make_device_response(DEVICE_A, "PHYSICAL"),
                    make_device_response(DEVICE_CLOUD, "CLOUD"),
                ]
            ),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_CLOUD]})
    assert patch_resp.status_code == 400
    assert "topology type" in patch_resp.json()["detail"].lower()


# --- Health endpoint ---


@pytest.mark.asyncio
async def test_health_endpoint(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["service"] == "reservations"


# --- Visibility / ACL tests ---


@pytest.fixture
async def non_admin_client():
    """Client with non-admin role for ACL tests."""
    non_admin_payload = {
        "sub": USER_ID,
        "username": "testuser",
        "role": "user",
    }
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: non_admin_payload
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def admin_client():
    """Client with admin role (bypasses visibility checks)."""
    admin_payload = {
        "sub": USER_ID,
        "username": "adminuser",
        "role": "admin",
    }
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: admin_payload
    app.dependency_overrides[require_admin] = lambda: admin_payload
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_create_reservation_non_admin_invisible_device_rejected(non_admin_client):
    """Non-admin user trying to reserve an invisible device gets 403."""
    visible_set = {DEVICE_A}  # only DEVICE_A is visible
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value=visible_set),
        ),
    ):
        resp = await non_admin_client.post(
            "/",
            json={
                "device_ids": [DEVICE_B],
                "purpose": "test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 403
    assert "access" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_create_reservation_non_admin_visible_device_succeeds(non_admin_client):
    """Non-admin user can reserve a visible device."""
    visible_set = {DEVICE_A}
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value=visible_set),
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await non_admin_client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_reservation_admin_skips_visibility(admin_client):
    """Admin user skips visibility checks entirely."""
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await admin_client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_reservation_visibility_fetch_failure_allows(non_admin_client):
    """If _fetch_visible_device_ids returns None (network error), creation proceeds."""
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        resp = await non_admin_client.post(
            "/",
            json={
                "device_ids": [DEVICE_A],
                "purpose": "test",
                "start_time": START,
                "end_time": END,
            },
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_update_reservation_non_admin_invisible_device_rejected(non_admin_client):
    """Non-admin user trying to add invisible device to reservation gets 403."""
    # First create as admin to have a reservation
    admin_payload = {"sub": USER_ID, "username": "adminuser", "role": "admin"}
    app.dependency_overrides[get_current_user_payload] = lambda: admin_payload
    resp = await _create_test_reservation(non_admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    # Switch back to non-admin
    non_admin_payload = {"sub": USER_ID, "username": "testuser", "role": "user"}
    app.dependency_overrides[get_current_user_payload] = lambda: non_admin_payload

    visible_set = {DEVICE_A}  # DEVICE_B not visible
    with patch(
        "app.routers.reservations._fetch_visible_device_ids",
        new=AsyncMock(return_value=visible_set),
    ):
        patch_resp = await non_admin_client.patch(
            f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_B]}
        )
    assert patch_resp.status_code == 403


@pytest.mark.asyncio
async def test_update_reservation_inventory_unreachable_on_extension(client):
    """When inventory is unreachable during the extension conflict check, every
    device is treated as exclusive: a later booking of DEVICE_A inside the
    extended window refuses the PATCH with 409 and the end time is unchanged
    (issue #1136). Skipping the check on a failed fetch would answer 200."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]
    old_end = resp.json()["end_time"]

    later = await _create_test_reservation(
        client,
        device_ids=[DEVICE_A],
        start_time=(NOW + timedelta(hours=4)).isoformat(),
        end_time=(NOW + timedelta(hours=6)).isoformat(),
    )
    assert later.status_code == 201

    new_end = (NOW + timedelta(hours=5)).isoformat()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=Exception("Connection refused")),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"end_time": new_end})
    assert patch_resp.status_code == 409
    detail = patch_resp.json()["detail"]
    assert DEVICE_A in detail
    assert detail.endswith("already reserved in the extended window")

    get_resp = await client.get(f"/{res_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["end_time"] == old_end


@pytest.mark.asyncio
async def test_update_reservation_add_non_exclusive_device(client):
    """Adding a non-exclusive device should skip availability check for that device."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    non_excl = make_device_response(DEVICE_B)
    non_excl["exclusive"] = False
    non_excl["status"] = "RESERVED"  # non-exclusive can be RESERVED

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A), non_excl]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    assert patch_resp.status_code == 200
    assert len(patch_resp.json()["device_ids"]) == 2


@pytest.mark.asyncio
async def test_update_reservation_inventory_unreachable_on_device_change(client):
    """When inventory is unreachable during device_ids change, returns 503."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=RuntimeError("Connection refused")),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    assert patch_resp.status_code == 503


@pytest.mark.asyncio
async def test_update_reservation_device_not_found_on_change(client):
    """When a device in the new set is not found, returns 400."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=ValueError("Device not found")),
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    assert patch_resp.status_code == 400


@pytest.mark.asyncio
async def test_update_reservation_remove_device_releases_exclusive(client):
    """Removing an exclusive device should call _update_device_statuses with AVAILABLE."""
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A, DEVICE_B])
    assert resp.status_code == 201
    res_id = resp.json()["id"]

    mock_update_statuses = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(DEVICE_A)]),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=mock_update_statuses,
        ),
    ):
        patch_resp = await client.patch(f"/{res_id}", json={"device_ids": [DEVICE_A]})
    assert patch_resp.status_code == 200
    # _update_device_statuses called for removed device with AVAILABLE
    assert mock_update_statuses.call_count >= 1
    calls = mock_update_statuses.call_args_list
    # Find the AVAILABLE call (for released device)
    available_calls = [c for c in calls if c[0][1] == "AVAILABLE"]
    assert len(available_calls) >= 1


@pytest.mark.asyncio
async def test_calendar_non_admin_visibility_filtering(non_admin_client):
    """Non-admin calendar query filters by visible devices."""
    # Create reservation as admin first
    admin_payload = {"sub": USER_ID, "username": "admin", "role": "admin"}
    app.dependency_overrides[get_current_user_payload] = lambda: admin_payload
    resp = await _create_test_reservation(non_admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201

    # Switch to non-admin
    non_admin_payload = {"sub": USER_ID, "username": "testuser", "role": "user"}
    app.dependency_overrides[get_current_user_payload] = lambda: non_admin_payload

    range_start = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    range_end = (NOW + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%S")

    # Visible devices include DEVICE_A, so reservation is visible
    with patch(
        "app.routers.reservations._fetch_visible_device_ids_strict",
        new=AsyncMock(return_value={DEVICE_A}),
    ):
        resp = await non_admin_client.get(
            f"/calendar?range_start={range_start}&range_end={range_end}"
        )
    assert resp.status_code == 200
    assert len(resp.json()) >= 1

    # Visible devices do NOT include DEVICE_A, so reservation is filtered out
    with patch(
        "app.routers.reservations._fetch_visible_device_ids_strict",
        new=AsyncMock(return_value={str(uuid.uuid4())}),
    ):
        resp = await non_admin_client.get(
            f"/calendar?range_start={range_start}&range_end={range_end}"
        )
    assert resp.status_code == 200
    assert len(resp.json()) == 0


@pytest.mark.asyncio
async def test_update_reservation_conflict_on_added_device(client):
    """Adding a device that has a conflicting reservation returns 409."""
    # Create reservation A with DEVICE_A
    resp_a = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp_a.status_code == 201

    # Create reservation B with DEVICE_B in the same window
    resp_b = await _create_test_reservation(client, device_ids=[DEVICE_B])
    assert resp_b.status_code == 201
    res_b_id = resp_b.json()["id"]

    # Try to add DEVICE_A to reservation B - should conflict with reservation A
    with (
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(
                return_value=[make_device_response(DEVICE_A), make_device_response(DEVICE_B)]
            ),
        ),
        patch(
            "app.services.reservation_service._update_device_statuses",
            new=AsyncMock(),
        ),
    ):
        patch_resp = await client.patch(f"/{res_b_id}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    assert patch_resp.status_code == 409


async def _seed_reservation(
    user_id: str,
    owner_name: str,
    device_ids: list[str],
    start: datetime,
    end: datetime,
    res_status: ReservationStatus = ReservationStatus.COMPLETED,
    purpose_category: str | None = None,
) -> None:
    async with TestSessionLocal() as session:
        session.add(
            Reservation(
                id=uuid.uuid4(),
                user_id=uuid.UUID(user_id),
                owner_name=owner_name,
                device_ids=list(device_ids),
                topology_id=None,
                topology_type=TopologyType.PHYSICAL,
                start_time=start,
                end_time=end,
                status=res_status,
                purpose_category=purpose_category,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_utilization_report_admin(admin_client):
    window_start = NOW - timedelta(days=30)
    window_end = NOW

    # User A: 2 completed reservations (DEVICE_A only) totaling 5h
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=5, hours=3),
        NOW - timedelta(days=5),
    )
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=2, hours=2),
        NOW - timedelta(days=2),
    )
    # User B: 1 completed reservation on DEVICE_A + DEVICE_B, 4h
    await _seed_reservation(
        OTHER_USER_ID,
        "bob",
        [DEVICE_A, DEVICE_B],
        NOW - timedelta(days=1, hours=4),
        NOW - timedelta(days=1),
    )
    # Cancelled reservation in window: must be excluded with default filter
    await _seed_reservation(
        OTHER_USER_ID,
        "bob",
        [DEVICE_B],
        NOW - timedelta(days=3, hours=10),
        NOW - timedelta(days=3),
        res_status=ReservationStatus.CANCELLED,
    )
    # Completed but fully outside the window: must be excluded
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=60, hours=5),
        NOW - timedelta(days=60),
    )
    # Spans window boundary: 4h of its 8h total fall inside
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_CLOUD],
        window_start - timedelta(hours=4),
        window_start + timedelta(hours=4),
    )

    resp = await admin_client.get(
        "/reports/utilization",
        params={"start": window_start.isoformat(), "end": window_end.isoformat()},
    )
    assert resp.status_code == 200
    data = resp.json()

    # Alice: 3+2 (full) + 4 (clamped) = 9h. Bob: 4h. Total: 13h.
    assert data["total_hours"] == pytest.approx(13.0, abs=0.01)
    assert data["total_reservations"] == 4

    by_user = {b["owner_name"]: b for b in data["by_user"]}
    assert by_user["alice"]["hours"] == pytest.approx(9.0, abs=0.01)
    assert by_user["alice"]["reservation_count"] == 3
    assert by_user["bob"]["hours"] == pytest.approx(4.0, abs=0.01)
    assert by_user["bob"]["reservation_count"] == 1
    # Sorted by hours desc: alice (9) before bob (4)
    assert data["by_user"][0]["owner_name"] == "alice"

    by_device = {b["device_id"]: b for b in data["by_device"]}
    # DEVICE_A: alice 3+2 + bob 4 = 9h
    assert by_device[DEVICE_A]["hours"] == pytest.approx(9.0, abs=0.01)
    assert by_device[DEVICE_A]["reservation_count"] == 3
    # DEVICE_B: bob 4h
    assert by_device[DEVICE_B]["hours"] == pytest.approx(4.0, abs=0.01)
    # DEVICE_CLOUD: alice clamped 4h
    assert by_device[DEVICE_CLOUD]["hours"] == pytest.approx(4.0, abs=0.01)


@pytest.mark.asyncio
async def test_utilization_report_non_admin_forbidden(client):
    window_start = NOW - timedelta(days=30)
    window_end = NOW
    resp = await client.get(
        "/reports/utilization",
        params={"start": window_start.isoformat(), "end": window_end.isoformat()},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_utilization_report_includes_topology_and_run_count(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    with patch(
        "app.routers.reservations.fetch_execution_run_count",
        new=AsyncMock(return_value=11),
    ):
        resp = await admin_client.get(
            "/reports/utilization",
            params={"start": window_start.isoformat(), "end": window_end.isoformat()},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["execution_run_count"] == 11
    assert any(b["topology_type"] == "PHYSICAL" for b in data["by_topology_type"])


@pytest.mark.asyncio
async def test_utilization_report_rejects_inverted_window(admin_client):
    now = NOW
    resp = await admin_client.get(
        "/reports/utilization",
        params={"start": now.isoformat(), "end": (now - timedelta(hours=1)).isoformat()},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_utilization_report_span_over_max_rejected(admin_client):
    """A window wider than utilization_max_span_days is rejected with 422
    (issue #389), instead of silently loading an unbounded result set."""
    from app.config import settings

    start = NOW.isoformat()
    end = (NOW + timedelta(days=settings.utilization_max_span_days + 1)).isoformat()
    resp = await admin_client.get("/reports/utilization", params={"start": start, "end": end})
    assert resp.status_code == 422
    assert str(settings.utilization_max_span_days) in resp.json()["detail"]


@pytest.mark.asyncio
async def test_utilization_report_span_at_max_succeeds(admin_client):
    """A window exactly at utilization_max_span_days still succeeds."""
    from app.config import settings

    start = NOW.isoformat()
    end = (NOW + timedelta(days=settings.utilization_max_span_days)).isoformat()
    resp = await admin_client.get("/reports/utilization", params={"start": start, "end": end})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_utilization_report_csv_span_over_max_rejected(admin_client):
    """The CSV route enforces the same utilization_max_span_days guard (issue #389)."""
    from app.config import settings

    start = NOW.isoformat()
    end = (NOW + timedelta(days=settings.utilization_max_span_days + 1)).isoformat()
    resp = await admin_client.get(
        "/reports/utilization.csv",
        params={"start": start, "end": end, "section": "user"},
    )
    assert resp.status_code == 422
    assert str(settings.utilization_max_span_days) in resp.json()["detail"]


@pytest.mark.asyncio
async def test_utilization_report_csv_user_section(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    resp = await admin_client.get(
        "/reports/utilization.csv",
        params={
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "section": "user",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    body = resp.text
    assert body.splitlines()[0] == "user_id,owner_name,hours,reservation_count"
    assert "alice" in body


@pytest.mark.asyncio
async def test_utilization_report_csv_device_section(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    resp = await admin_client.get(
        "/reports/utilization.csv",
        params={
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "section": "device",
        },
    )
    assert resp.status_code == 200
    body = resp.text
    assert (
        body.splitlines()[0]
        == "device_id,hours,reservation_count,transit_reservations,transit_hours,device_name"
    )
    assert DEVICE_A in body


@pytest.mark.asyncio
async def test_utilization_report_cabling_unreachable_is_503(admin_client):
    """Cabling transport failure fails CLOSED with the pinned detail (D4)."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    with (
        patch(
            "app.services.reporting_service._fetch_transit_devices",
            new=_real_fetch_transit_devices,
        ),
        patch(
            "app.services.reporting_service._cabling_fork_devices_batch",
            new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
        ),
    ):
        resp = await admin_client.get(
            "/reports/utilization",
            params={"start": window_start.isoformat(), "end": window_end.isoformat()},
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == {"error": "transit_gear_unavailable"}


@pytest.mark.asyncio
async def test_utilization_report_cabling_non_200_is_503(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    with (
        patch(
            "app.services.reporting_service._fetch_transit_devices",
            new=_real_fetch_transit_devices,
        ),
        patch(
            "app.services.reporting_service._cabling_fork_devices_batch",
            new=AsyncMock(return_value=httpx.Response(500, text="boom")),
        ),
    ):
        resp = await admin_client.get(
            "/reports/utilization",
            params={"start": window_start.isoformat(), "end": window_end.isoformat()},
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == {"error": "transit_gear_unavailable"}


@pytest.mark.asyncio
async def test_utilization_report_csv_cabling_unreachable_is_503(admin_client):
    """The CSV route fails closed the same way as the JSON route."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    with (
        patch(
            "app.services.reporting_service._fetch_transit_devices",
            new=_real_fetch_transit_devices,
        ),
        patch(
            "app.services.reporting_service._cabling_fork_devices_batch",
            new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
        ),
    ):
        resp = await admin_client.get(
            "/reports/utilization.csv",
            params={
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "section": "device",
            },
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == {"error": "transit_gear_unavailable"}


@pytest.mark.asyncio
async def test_utilization_report_csv_cabling_non_200_is_503(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    with (
        patch(
            "app.services.reporting_service._fetch_transit_devices",
            new=_real_fetch_transit_devices,
        ),
        patch(
            "app.services.reporting_service._cabling_fork_devices_batch",
            new=AsyncMock(return_value=httpx.Response(503, text="down")),
        ),
    ):
        resp = await admin_client.get(
            "/reports/utilization.csv",
            params={
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "section": "device",
            },
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == {"error": "transit_gear_unavailable"}


@pytest.mark.asyncio
async def test_utilization_report_include_transit_false_parses(admin_client):
    """?include_transit=false skips the cabling call entirely (D4)."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    fetch_mock = AsyncMock(return_value={})
    with patch("app.services.reporting_service._fetch_transit_devices", new=fetch_mock):
        resp = await admin_client.get(
            "/reports/utilization",
            params={
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "include_transit": "false",
            },
        )
    assert resp.status_code == 200
    fetch_mock.assert_not_called()
    data = resp.json()
    assert data["transit_included"] is False
    by_device = {b["device_id"]: b for b in data["by_device"]}
    assert by_device[DEVICE_A]["transit_reservations"] == 0


@pytest.mark.asyncio
async def test_utilization_report_include_transit_zero_parses(admin_client):
    """?include_transit=0 is accepted the same way as "false" (FastAPI bool coercion)."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
    )
    fetch_mock = AsyncMock(return_value={})
    with patch("app.services.reporting_service._fetch_transit_devices", new=fetch_mock):
        resp = await admin_client.get(
            "/reports/utilization",
            params={
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "include_transit": "0",
            },
        )
    assert resp.status_code == 200
    fetch_mock.assert_not_called()
    assert resp.json()["transit_included"] is False


@pytest.mark.asyncio
async def test_utilization_report_default_include_transit_is_true(admin_client):
    """No ?include_transit param defaults to True (echoed on the report)."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    resp = await admin_client.get(
        "/reports/utilization",
        params={"start": window_start.isoformat(), "end": window_end.isoformat()},
    )
    assert resp.status_code == 200
    assert resp.json()["transit_included"] is True


@pytest.mark.asyncio
async def test_utilization_report_includes_by_purpose(admin_client):
    """The JSON report's by_purpose breakdown (issue #646 phase 1) includes a
    literal "unclassified" bucket for a reservation with no purpose_category."""
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
        purpose_category="qa_regression",
    )
    await _seed_reservation(
        OTHER_USER_ID,
        "bob",
        [DEVICE_B],
        NOW - timedelta(days=1, hours=1),
        NOW - timedelta(days=1),
        purpose_category=None,
    )
    resp = await admin_client.get(
        "/reports/utilization",
        params={"start": window_start.isoformat(), "end": window_end.isoformat()},
    )
    assert resp.status_code == 200
    by_purpose = {b["purpose_category"]: b for b in resp.json()["by_purpose"]}
    assert by_purpose["qa_regression"]["reservations"] == 1
    assert by_purpose["unclassified"]["reservations"] == 1


@pytest.mark.asyncio
async def test_utilization_report_csv_purpose_section(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    await _seed_reservation(
        USER_ID,
        "alice",
        [DEVICE_A],
        NOW - timedelta(days=1, hours=2),
        NOW - timedelta(days=1),
        purpose_category="qa_regression",
    )
    resp = await admin_client.get(
        "/reports/utilization.csv",
        params={
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "section": "purpose",
        },
    )
    assert resp.status_code == 200
    body = resp.text
    assert body.splitlines()[0] == "purpose_category,reservations,device_hours"
    assert "qa_regression" in body


@pytest.mark.asyncio
async def test_utilization_report_csv_rejects_unknown_section(admin_client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    resp = await admin_client.get(
        "/reports/utilization.csv",
        params={
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "section": "template",
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_utilization_report_csv_non_admin_forbidden(client):
    window_start = NOW - timedelta(days=7)
    window_end = NOW
    resp = await client.get(
        "/reports/utilization.csv",
        params={
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "section": "user",
        },
    )
    assert resp.status_code == 403


# --- /internal/active-users (ROADMAP #13 iter 2 alerting recipient resolver) ---


async def _insert_reservation_for_user(
    *,
    user_id: str,
    device_ids: list[str],
    status: ReservationStatus = ReservationStatus.ACTIVE,
    start_offset: timedelta = timedelta(minutes=-30),
    end_offset: timedelta = timedelta(hours=1),
) -> str:
    """Insert a reservation row tied to a specific user and device list."""
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as session:
        session.add(
            Reservation(
                id=rid,
                user_id=uuid.UUID(user_id),
                owner_name="seeded",
                device_ids=list(device_ids),
                topology_id=None,
                topology_type=TopologyType.PHYSICAL,
                purpose="active-users-test",
                start_time=now + start_offset,
                end_time=now + end_offset,
                status=status,
            )
        )
        await session.commit()
    return str(rid)


@pytest.mark.asyncio
async def test_active_users_returns_holders(internal_client):
    """Two active reservations on the same device, by different users."""
    await _insert_reservation_for_user(user_id=USER_ID, device_ids=[DEVICE_A])
    await _insert_reservation_for_user(user_id=OTHER_USER_ID, device_ids=[DEVICE_A])

    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    ids = {str(uid) for uid in resp.json()}
    assert ids == {USER_ID, OTHER_USER_ID}


@pytest.mark.asyncio
async def test_active_users_dedupes_same_user_multiple_reservations(internal_client):
    """A user with two active reservations on the same device appears once."""
    await _insert_reservation_for_user(user_id=USER_ID, device_ids=[DEVICE_A])
    await _insert_reservation_for_user(user_id=USER_ID, device_ids=[DEVICE_A, DEVICE_B])

    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    ids = [str(uid) for uid in resp.json()]
    assert ids == [USER_ID]


@pytest.mark.asyncio
async def test_active_users_filters_by_time_window(internal_client):
    """A reservation whose window has not started yet is not returned."""
    await _insert_reservation_for_user(
        user_id=USER_ID,
        device_ids=[DEVICE_A],
        start_offset=timedelta(hours=1),
        end_offset=timedelta(hours=2),
    )
    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_active_users_filters_by_status(internal_client):
    """Only ACTIVE reservations count; PENDING/COMPLETED/CANCELLED are skipped."""
    await _insert_reservation_for_user(
        user_id=USER_ID,
        device_ids=[DEVICE_A],
        status=ReservationStatus.COMPLETED,
    )
    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_active_users_filters_by_device(internal_client):
    """Reservations on a different device do not bleed in."""
    await _insert_reservation_for_user(user_id=USER_ID, device_ids=[DEVICE_B])
    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_active_users_requires_valid_internal_token(internal_client):
    await _insert_reservation_for_user(user_id=USER_ID, device_ids=[DEVICE_A])
    resp = await internal_client.get(
        "/internal/active-users",
        params={"device_id": DEVICE_A},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_fetch_visible_device_ids_forwards_jwt_not_internal_token():
    """Regression: the inventory /device-groups/visible-devices endpoint is
    JWT-guarded, so this call must forward the caller's Bearer token. Previously
    it sent only X-Internal-Token, got 401, swallowed it, and returned None,
    silently disabling non-admin device-visibility filtering."""
    from app.routers.reservations import _fetch_visible_device_ids

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"device_ids": [DEVICE_A]}

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
        result = await _fetch_visible_device_ids(uuid.uuid4(), "jwt-token-123")

    mock_client.get.assert_called_once()
    headers = mock_client.get.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer jwt-token-123"
    assert "X-Internal-Token" not in headers
    assert result == {DEVICE_A}


# --- calendar fails closed when visibility cannot be answered (issue #1000) ---

CALENDAR_UNAVAILABLE_DETAIL = (
    "Could not verify device visibility; reservations were not returned. Retry the request."
)


def _visible_devices_client(*, response=None, exc=None):
    """A stand-in httpx.AsyncClient for the router's visible-devices call."""
    mock_client = AsyncMock()
    if exc is not None:
        mock_client.get.side_effect = exc
    else:
        mock_client.get.return_value = response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


def _resp(status_code, body=None, json_exc=None):
    r = MagicMock()
    r.status_code = status_code
    if json_exc is not None:
        r.json.side_effect = json_exc
    else:
        r.json.return_value = body
    return r


_CALENDAR_LOOKUP_FAILURES = {
    "transport_error": dict(exc=httpx.ConnectError("inventory down")),
    "non_200": dict(response=_resp(500, {"detail": "boom"})),
    "forbidden": dict(response=_resp(401, {"detail": "nope"})),
    "non_json_body": dict(response=_resp(200, json_exc=ValueError("not json"))),
    "body_not_an_object": dict(response=_resp(200, ["a"])),
    "device_ids_missing": dict(response=_resp(200, {})),
    "device_ids_not_a_list": dict(response=_resp(200, {"device_ids": "x"})),
    "device_ids_not_strings": dict(response=_resp(200, {"device_ids": [1, 2]})),
    "transport_timeout": dict(exc=httpx.ReadTimeout("inventory slow")),
    # A non-200 is refused on its status alone: each of these carries a body of
    # the accepted shape that names the seeded device (issue #1533).
    **{
        f"status_{code}_with_a_well_formed_body": dict(
            response=_resp(code, {"device_ids": [DEVICE_A]})
        )
        for code in (201, 204, 302, 304, 400, 404, 429, 500, 502, 503)
    },
}


def _calendar_params():
    return {
        "range_start": (NOW - timedelta(hours=1)).isoformat(),
        "range_end": (NOW + timedelta(hours=10)).isoformat(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(_CALENDAR_LOOKUP_FAILURES))
async def test_calendar_non_admin_fails_closed_when_visibility_is_unanswerable(
    admin_client, failure
):
    resp = await _create_test_reservation(admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201

    non_admin_payload = {"sub": USER_ID, "username": "testuser", "role": "user"}
    app.dependency_overrides[get_current_user_payload] = lambda: non_admin_payload
    mock_client = _visible_devices_client(**_CALENDAR_LOOKUP_FAILURES[failure])
    with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
        cal = await admin_client.get("/calendar", params=_calendar_params())
    assert cal.status_code == 503
    assert cal.json() == {"detail": CALENDAR_UNAVAILABLE_DETAIL}
    mock_client.get.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(_CALENDAR_LOOKUP_FAILURES))
async def test_calendar_admin_is_unfiltered_and_never_asks_for_visibility(admin_client, failure):
    resp = await _create_test_reservation(admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    mock_client = _visible_devices_client(**_CALENDAR_LOOKUP_FAILURES[failure])
    with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
        cal = await admin_client.get("/calendar", params=_calendar_params())
    assert cal.status_code == 200
    assert [r["id"] for r in cal.json()] == [resp.json()["id"]]
    mock_client.get.assert_not_called()


@pytest.mark.asyncio
async def test_calendar_non_admin_with_a_real_answer_is_filtered(admin_client):
    resp = await _create_test_reservation(admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    non_admin_payload = {"sub": USER_ID, "username": "testuser", "role": "user"}
    app.dependency_overrides[get_current_user_payload] = lambda: non_admin_payload
    for visible, expected in (([DEVICE_A], 1), ([], 0)):
        mock_client = _visible_devices_client(response=_resp(200, {"device_ids": visible}))
        with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
            cal = await admin_client.get("/calendar", params=_calendar_params())
        assert cal.status_code == 200
        assert len(cal.json()) == expected


@pytest.mark.asyncio
async def test_create_visibility_precheck_still_skips_on_a_misshapen_answer(non_admin_client):
    """Create keeps the lenient pre-check: the batch device fetch fails closed instead."""
    mock_client = _visible_devices_client(response=_resp(200, {"device_ids": "x"}))
    with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
        resp = await _create_test_reservation(non_admin_client, device_ids=[DEVICE_A])
    assert resp.status_code == 201


# --- calendar visibility is the caller's, row by row; PATCH pre-check scope (issue #1533) ---

CALLER_ID = str(uuid.uuid4())
CALLER_TOKEN = "caller-jwt-1533"
# Visible to OTHER_USER_ID only, never to CALLER_ID.
DEVICE_X = str(uuid.uuid4())
_ROLES = ("user", "admin", "superadmin")
_ADMIN_ROLES = ("admin", "superadmin")
_EDITABLE = (ReservationStatus.ACTIVE, ReservationStatus.PENDING)


def _client_as(sub: str, role: str, token: str = CALLER_TOKEN) -> AsyncClient:
    payload = {"sub": sub, "username": f"{role}-1533", "role": role}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: payload
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=token
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _visibility_by_user(answers: dict[str, list[str]]):
    """A stand-in httpx.AsyncClient whose GET answers 200 with the device ids that
    `answers` gives for the queried `user_id` (an unknown user sees none)."""
    mock_client = _visible_devices_client(response=None)

    async def get(url, **kwargs):
        user_id = kwargs.get("params", {}).get("user_id")
        return _resp(200, {"device_ids": answers.get(user_id, [])})

    mock_client.get.side_effect = get
    return mock_client


def _outbound_calls(mock_client) -> list[str]:
    """The client methods the router called, magic methods left out."""
    return [name for name, _, _ in mock_client.method_calls if not name.startswith("__")]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _ROLES)
async def test_calendar_visibility_is_the_callers_and_judged_per_row(role):
    """RES-CAL-1 and RES-CAL-3: the calendar holds every user's overlapping rows;
    for a non-admin only those whose own devices are ALL visible to the CALLER.

    Inventory answers per user: the caller sees DEVICE_A and DEVICE_B, the other
    user also sees DEVICE_X. The caller's own row on DEVICE_A and the other
    user's row on DEVICE_B come back; the other user's row on DEVICE_A plus
    DEVICE_X and the caller's row on DEVICE_X do not. The one lookup is a GET of
    inventory's visible-devices URL for the caller's user id, carrying the
    caller's bearer token and no internal token. Admins and superadmins get all
    four rows and never ask.
    """
    rows = [
        await _insert_reservation_for_user(
            user_id=owner,
            device_ids=devices,
            start_offset=timedelta(minutes=start_min),
            end_offset=timedelta(minutes=start_min + 30),
        )
        for owner, devices, start_min in (
            (CALLER_ID, [DEVICE_X], 180),
            (OTHER_USER_ID, [DEVICE_A, DEVICE_X], 120),
            (OTHER_USER_ID, [DEVICE_B], 60),
            (CALLER_ID, [DEVICE_A], -30),
        )
    ]
    caller_x, other_a_x, other_b, caller_a = rows
    mock_client = _visibility_by_user(
        {CALLER_ID: [DEVICE_A, DEVICE_B], OTHER_USER_ID: [DEVICE_A, DEVICE_B, DEVICE_X]}
    )
    from app.config import settings

    try:
        async with _client_as(CALLER_ID, role) as ac:
            with patch("app.routers.reservations.httpx.AsyncClient", return_value=mock_client):
                cal = await ac.get("/calendar", params=_calendar_params())
    finally:
        app.dependency_overrides.clear()

    assert cal.status_code == 200, cal.text
    got = [r["id"] for r in cal.json()]
    if role in _ADMIN_ROLES:
        assert got == [caller_a, other_b, other_a_x, caller_x]
        assert _outbound_calls(mock_client) == []
        return
    assert got == [caller_a, other_b]
    assert _outbound_calls(mock_client) == ["get"]
    call = mock_client.get.call_args
    assert call.args == (f"{settings.inventory_service_url}/device-groups/visible-devices",)
    assert call.kwargs["params"] == {"user_id": CALLER_ID}
    assert call.kwargs["headers"]["Authorization"] == f"Bearer {CALLER_TOKEN}"
    assert "X-Internal-Token" not in call.kwargs["headers"]


async def _insert_editable_row(
    status: ReservationStatus, devices: list[str], topology_id: str | None = None
) -> str:
    """One CALLER_ID row in an editable status: ACTIVE now, or PENDING later."""
    if status == ReservationStatus.ACTIVE:
        start, end = timedelta(minutes=-30), timedelta(hours=3)
    else:
        start, end = timedelta(hours=2), timedelta(hours=5)
    rid = await _insert_reservation_for_user(
        user_id=CALLER_ID, device_ids=devices, status=status, start_offset=start, end_offset=end
    )
    if topology_id is not None:
        async with TestSessionLocal() as session:
            row = await session.get(Reservation, uuid.UUID(rid))
            row.topology_id = uuid.UUID(topology_id)
            await session.commit()
    return rid


async def _stored(rid: str) -> Reservation:
    async with TestSessionLocal() as session:
        return await session.get(Reservation, uuid.UUID(rid))


def _patch_mocks(*, visible: set[str], validate=None):
    """The router's visibility helper plus the service's inventory and cabling helpers.

    The visibility helper is autospecced, so a call is compared after binding to the
    real signature: the same values passed by position or by keyword match."""
    return (
        patch(
            "app.routers.reservations._fetch_visible_device_ids_strict",
            autospec=True,
            return_value=visible,
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=[make_device_response(d) for d in (DEVICE_A, DEVICE_B)]),
        ),
        patch(
            "app.services.reservation_service._validate_topology_connectivity",
            new=validate if validate is not None else AsyncMock(return_value=None),
        ),
        patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _EDITABLE, ids=lambda s: s.value)
@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("field", ["end_time", "purpose", "purpose_with_null_device_ids"])
async def test_patch_without_device_ids_never_runs_the_visibility_precheck(field, role, status):
    """RES-PATCH-7 applies to a non-admin's new device_ids only: a PATCH of only
    end_time or only purpose, or of purpose with `device_ids` sent as null (#1551),
    by any role, answers 200 with the field written and the device set unchanged,
    and never asks inventory for visibility, even though the lookup would answer
    with a set that leaves out the row's own device."""
    rid = await _insert_editable_row(status, [DEVICE_A])
    before = await _stored(rid)
    end = before.end_time.replace(tzinfo=timezone.utc)
    if field == "end_time":
        body = {"end_time": (end - timedelta(hours=1)).isoformat()}
    elif field == "purpose":
        body = {"purpose": "purpose set by #1533"}
    else:
        body = {"purpose": "purpose set by #1533", "device_ids": None}
    visible_mock, fetch, validate, statuses = _patch_mocks(visible={DEVICE_B})
    try:
        async with _client_as(CALLER_ID, role) as ac:
            with visible_mock as lookup, fetch, validate, statuses:
                resp = await ac.patch(f"/{rid}", json=body)
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200, resp.text
    lookup.assert_not_awaited()
    after = await _stored(rid)
    assert {str(d) for d in after.device_ids} == {DEVICE_A}
    if field == "end_time":
        assert after.end_time.replace(tzinfo=timezone.utc) == end - timedelta(hours=1)
        assert after.purpose == before.purpose
    else:
        assert after.purpose == "purpose set by #1533"
        assert after.end_time == before.end_time


# The visibility lookup's answer for a PATCH asking for [DEVICE_A, DEVICE_B] on a row
# that already holds DEVICE_A.
_PATCH_VISIBLE_SETS = {
    "both_visible": {DEVICE_A, DEVICE_B},
    "added_device_invisible": {DEVICE_A},
    "held_device_invisible": {DEVICE_B},
    "nothing_visible": set(),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _EDITABLE, ids=lambda s: s.value)
@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("visible_case", sorted(_PATCH_VISIBLE_SETS))
async def test_patch_judges_the_added_device_for_a_non_admin_only(visible_case, role, status):
    """RES-PATCH-7: a device a non-admin's PATCH adds must be visible to them. The
    owner's row holds DEVICE_A and the PATCH asks for DEVICE_A plus DEVICE_B, so
    DEVICE_B alone is judged (issue #2281).

    A non-admin is checked once, for their own user id with their own token. They
    get 200 when DEVICE_B is visible, whether or not the already-held DEVICE_A is;
    when it is not, or the lookup answers that nothing is visible, they get the 403
    with the pinned wording, the device fetch is never awaited, and the stored device
    set is unchanged. An admin or superadmin is never checked and gets 200 in every
    case."""
    rid = await _insert_editable_row(status, [DEVICE_A])
    visible = _PATCH_VISIBLE_SETS[visible_case]
    visible_mock, fetch, validate, statuses = _patch_mocks(visible=visible)
    try:
        async with _client_as(CALLER_ID, role) as ac:
            with visible_mock as lookup, fetch as fetch_mock, validate, statuses:
                resp = await ac.patch(f"/{rid}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    finally:
        app.dependency_overrides.clear()

    stored = {str(d) for d in (await _stored(rid)).device_ids}
    if role in _ADMIN_ROLES:
        lookup.assert_not_awaited()
    else:
        lookup.assert_awaited_once_with(uuid.UUID(CALLER_ID), CALLER_TOKEN)
    if role not in _ADMIN_ROLES and DEVICE_B not in visible:
        assert resp.status_code == 403
        assert resp.json() == {"detail": "You do not have access to one or more requested devices"}
        fetch_mock.assert_not_awaited()
        assert stored == {DEVICE_A}
        return
    assert resp.status_code == 200, resp.text
    assert stored == {DEVICE_A, DEVICE_B}


# --- PATCH check order: owner, then status, then visibility (issues #1551, #2281) ---

# The PATCH target: a reservation id that does not exist, or a row holding DEVICE_A
# owned by the caller or by another user, in every status.
_ORDER_TARGETS = [("missing", None)] + [
    (owner, status) for owner in ("own", "other") for status in ReservationStatus
]
# The visibility lookup answers {DEVICE_A}; "visible" names only DEVICE_A, "invisible"
# also names DEVICE_B. Both keep DEVICE_A, so an edit that goes through only adds.
_ORDER_BODIES = {"visible": [DEVICE_A], "invisible": [DEVICE_A, DEVICE_B]}


def _admin_add_is_judged_for_the_owner(role, body_case, owner, status) -> bool:
    """RES-PATCH-7's owner rule (issue #2164): an admin's PATCH of another user's
    editable row that adds a device is judged against the owner's visibility."""
    return (
        role in _ADMIN_ROLES
        and owner == "other"
        and status in _EDITABLE
        and body_case == "invisible"
    )


def _expected_order_answer(role, body_case, owner, status) -> tuple[int, str | None]:
    """The spec's order for PATCH /{id}: RES-PATCH-2 (the caller: the owner, or an
    admin on any owner's row since issue #2164; anyone else 404), then RES-PATCH-1
    (status, 400), then RES-PATCH-7 (403): a non-admin's add by their own visibility,
    an admin's add to another user's row by its owner's."""
    if owner == "missing" or (owner == "other" and role not in _ADMIN_ROLES):
        return 404, "Reservation not found"
    if status not in _EDITABLE:
        return 400, f"Cannot update a {status.value} reservation"
    if _admin_add_is_judged_for_the_owner(role, body_case, owner, status):
        # The lookup answers {DEVICE_A} for the owner too, so the added DEVICE_B is
        # one the owner cannot see.
        return (
            403,
            "The reservation's owner does not have access to one or more of the devices "
            "being added",
        )
    if role not in _ADMIN_ROLES and body_case == "invisible":
        return 403, "You do not have access to one or more requested devices"
    return 200, None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner,status",
    _ORDER_TARGETS,
    ids=[
        owner if status is None else f"{owner}-{status.value}" for owner, status in _ORDER_TARGETS
    ],
)
@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.parametrize("body_case", sorted(_ORDER_BODIES))
async def test_patch_judges_an_added_device_after_the_owner_and_status_checks(
    body_case, role, owner, status
):
    """RES-PATCH-2, RES-PATCH-1, RES-PATCH-7 (issues #1551, #2281): the visibility of an
    added device is asked after the owner and status checks.

    A non-admin meets the owner check first, 404 for a missing id or another user's
    row, and then the status check, 400 with the status named; both are the same
    whichever devices the body names, so neither tells what a row they do not own
    holds. Only on their own editable row does adding the invisible DEVICE_B answer
    403, after one lookup, for the caller with the caller's token. The body that adds
    nothing is never looked up. An admin or superadmin is not looked up for
    themselves: 404 only for a missing id, the edit on their own row, and on another
    user's editable row the owner's visibility, looked up once for the owner with the
    admin's token, which refuses the added DEVICE_B with 403 (issue #2164). Every
    refusal leaves the stored device set unchanged and never reaches the device
    fetch."""
    if owner == "missing":
        rid = str(uuid.uuid4())
    else:
        future = status == ReservationStatus.PENDING
        rid = await _insert_reservation_for_user(
            user_id=CALLER_ID if owner == "own" else OTHER_USER_ID,
            device_ids=[DEVICE_A],
            status=status,
            start_offset=timedelta(hours=2) if future else timedelta(minutes=-30),
            end_offset=timedelta(hours=5) if future else timedelta(hours=3),
        )
    visible_mock, fetch, validate, statuses = _patch_mocks(visible={DEVICE_A})
    # The other user is a regular user (RES-PATCH-7 reads the owner's role first).
    role_read = patch(
        "app.services.reservation_service._owner_is_admin", new=AsyncMock(return_value=False)
    )
    try:
        async with _client_as(CALLER_ID, role) as ac:
            with visible_mock as lookup, fetch as fetch_mock, validate, statuses, role_read as rr:
                resp = await ac.patch(f"/{rid}", json={"device_ids": _ORDER_BODIES[body_case]})
    finally:
        app.dependency_overrides.clear()

    code, detail = _expected_order_answer(role, body_case, owner, status)
    assert resp.status_code == code, resp.text
    if _admin_add_is_judged_for_the_owner(role, body_case, owner, status):
        rr.assert_awaited_once_with(uuid.UUID(OTHER_USER_ID))
        lookup.assert_awaited_once_with(uuid.UUID(OTHER_USER_ID), CALLER_TOKEN)
    elif role in _ADMIN_ROLES:
        rr.assert_not_awaited()
        lookup.assert_not_awaited()
    else:
        rr.assert_not_awaited()
        if code == 403:
            lookup.assert_awaited_once_with(uuid.UUID(CALLER_ID), CALLER_TOKEN)
        else:
            lookup.assert_not_awaited()
    stored = None if owner == "missing" else {str(d) for d in (await _stored(rid)).device_ids}
    if code != 200:
        assert resp.json() == {"detail": detail}
        fetch_mock.assert_not_awaited()
        assert stored == (None if owner == "missing" else {DEVICE_A})
        return
    assert stored == set(_ORDER_BODIES[body_case])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _EDITABLE, ids=lambda s: s.value)
async def test_patch_topology_membership_break_is_400_with_the_structured_body(status):
    """RES-PATCH-8 and the error table: when the membership check refuses a
    device-set change on a topology-backed row (`_validate_topology_connectivity`
    raising `TopologyDeviceNotMember`), PATCH answers 400 with
    `{"error": "topology_device_not_member", "device_ids": [...]}` naming the
    devices the membership check named, after one validation call with the
    routing pass skipped; the stored device set is unchanged and no device status
    is written. An ACTIVE row here has no fork yet, so the topology still judges it."""
    topo_id = str(uuid.uuid4())
    foreign = [str(uuid.uuid4()), str(uuid.uuid4())]
    rid = await _insert_editable_row(status, [DEVICE_A], topology_id=topo_id)
    validate_mock = AsyncMock(side_effect=TopologyDeviceNotMember(foreign))
    visible_mock, fetch, validate, statuses = _patch_mocks(
        visible={DEVICE_A, DEVICE_B}, validate=validate_mock
    )
    no_fork = patch(
        "app.services.reservation_service._validate_fork_connectivity",
        new=AsyncMock(return_value=False),
    )
    try:
        async with _client_as(CALLER_ID, "user") as ac:
            with visible_mock, fetch, validate, no_fork, statuses as statuses_mock:
                resp = await ac.patch(f"/{rid}", json={"device_ids": [DEVICE_A, DEVICE_B]})
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 400
    assert resp.json() == {"detail": {"error": "topology_device_not_member", "device_ids": foreign}}
    validate_mock.assert_awaited_once_with(
        uuid.UUID(topo_id),
        [uuid.UUID(DEVICE_A), uuid.UUID(DEVICE_B)],
        check_routes=False,
        version_id=None,
        gone_is_nothing_to_judge=True,
    )
    statuses_mock.assert_not_awaited()
    assert {str(d) for d in (await _stored(rid)).device_ids} == {DEVICE_A}


# --- PATCH applies the maximum duration (issue #995) ---


@pytest.mark.asyncio
async def test_update_reservation_over_max_duration_returns_400(client):
    resp = await _create_test_reservation(client, device_ids=[DEVICE_A])
    assert resp.status_code == 201
    body = resp.json()
    start = datetime.fromisoformat(body["start_time"])
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    cap = 7200
    with patch("app.config.settings.reservation_max_duration_seconds", cap):
        over = await client.patch(
            f"/{body['id']}",
            json={"end_time": (start + timedelta(seconds=cap + 1)).isoformat()},
        )
        at = await client.patch(
            f"/{body['id']}",
            json={"end_time": (start + timedelta(seconds=cap)).isoformat()},
        )
    assert over.status_code == 400
    assert over.json() == {"detail": f"reservation duration exceeds the maximum of {cap}s"}
    assert at.status_code == 200
