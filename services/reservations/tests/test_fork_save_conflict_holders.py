"""The fork save's port-claim 409 names each holder the caller may see (issues #2068, #2153).

Cabling answers a cross-reservation port claim with `conflicts`, each naming the
holding reservation by id. Reservations adds the holder's `purpose` (one bounded line),
`owner_name`, `start_time`, and `end_time` under the calendar's rule (RES-CAL-1,
RES-CAL-3): every holder for an admin; for a non-admin, a holder they own or one all of
whose devices are visible to them, and none of another user's when visibility cannot be
read or is empty. Nothing cabling sent is removed or changed, and a failure while naming
leaves cabling's 409 as it was. The cabling call and the visibility lookup are stubbed.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import VisibleDevicesUnavailable, bearer_scheme
from httpx import ASGITransport, AsyncClient

from tests._harness import TestSessionLocal, override_bearer, override_get_db

CALLER_ID = str(uuid.uuid4())
HOLDER_OWNER_ID = str(uuid.uuid4())
CABLING = "app.routers.reservations._cabling_fork_call"
VISIBLE = "app.routers.reservations._fetch_visible_device_ids_strict"
MESSAGE = "One or more ports are already claimed by another active reservation"


def _client_as(sub: str, role: str) -> AsyncClient:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": sub,
        "username": "u",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _insert(
    owner: str, owner_name: str, devices: list[uuid.UUID], start, end, purpose: str | None = "p"
) -> uuid.UUID:
    async with TestSessionLocal() as db:
        res = Reservation(
            user_id=uuid.UUID(owner),
            owner_name=owner_name,
            device_ids=[str(d) for d in devices],
            topology_id=None,
            topology_type=TopologyType.PHYSICAL,
            purpose=purpose,
            start_time=start,
            end_time=end,
            status=ReservationStatus.ACTIVE,
        )
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return res.id


def _conflict_409(*conflicts: dict) -> httpx.Response:
    return httpx.Response(409, json={"detail": {"message": MESSAGE, "conflicts": list(conflicts)}})


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@pytest.fixture
async def scene():
    """The caller's own ACTIVE reservation, and another user's that holds a port on
    a shared device plus a second device of its own."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    shared, other = uuid.uuid4(), uuid.uuid4()
    start, end = now - timedelta(hours=1), now + timedelta(hours=3)
    mine = await _insert(CALLER_ID, "caller", [shared], start, end)
    holder = await _insert(HOLDER_OWNER_ID, "Pat Lee", [shared, other], start, end, "Firmware soak")
    return {
        "mine": mine,
        "holder": holder,
        "shared": shared,
        "other": other,
        "start": start,
        "end": end,
    }


async def _save(caller: str, role: str, cabling_answer: httpx.Response, rid: uuid.UUID):
    with patch(CABLING, new=AsyncMock(return_value=cabling_answer)):
        async with _client_as(caller, role) as ac:
            return await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})


def _entry(scene: dict, port: str = "eth3") -> dict:
    return {"reservation_id": str(scene["holder"]), "device_id": str(scene["shared"]), "port": port}


def _named(scene: dict, port: str = "eth3") -> dict:
    return {
        **_entry(scene, port),
        "purpose": "Firmware soak",
        "owner_name": "Pat Lee",
        "start_time": _iso(scene["start"]),
        "end_time": _iso(scene["end"]),
    }


@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_an_admin_sees_every_holders_name_and_window_and_visibility_is_not_asked(scene, role):
    shared = str(scene["shared"])
    unknown = {"reservation_id": str(uuid.uuid4()), "device_id": shared, "port": "eth4"}
    malformed = {"reservation_id": "not-a-uuid", "device_id": shared, "port": "eth5"}
    lookup = AsyncMock(return_value=set())
    with patch(VISIBLE, new=lookup):
        # An admin may save the caller's fork too (RES-FORK-4).
        resp = await _save(
            str(uuid.uuid4()), role, _conflict_409(_entry(scene), unknown, malformed), scene["mine"]
        )
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": {"message": MESSAGE, "conflicts": [_named(scene), unknown, malformed]}
    }
    lookup.assert_not_awaited()


async def test_a_user_who_sees_every_device_of_the_holder_sees_its_name_and_window(scene):
    lookup = AsyncMock(return_value={str(scene["shared"]), str(scene["other"])})
    with patch(VISIBLE, new=lookup):
        resp = await _save(CALLER_ID, "user", _conflict_409(_entry(scene)), scene["mine"])
    assert resp.status_code == 409
    assert resp.json()["detail"]["conflicts"] == [_named(scene)]
    lookup.assert_awaited_once()


async def test_a_user_who_cannot_see_one_device_of_the_holder_gets_cablings_entry_unchanged(
    scene,
):
    with patch(VISIBLE, new=AsyncMock(return_value={str(scene["shared"])})):
        resp = await _save(CALLER_ID, "user", _conflict_409(_entry(scene)), scene["mine"])
    assert resp.status_code == 409
    assert resp.json() == {"detail": {"message": MESSAGE, "conflicts": [_entry(scene)]}}
    assert "Firmware soak" not in resp.text and "Pat Lee" not in resp.text


@pytest.mark.parametrize(
    ("stored", "answered"),
    [
        (None, None),
        (" \n ", None),
        ("Soak\nof\tcores", "Soak of cores"),
        ("p" * 2000, "p" * 117 + "..."),
    ],
)
async def test_the_holders_purpose_is_one_bounded_line_or_null(scene, stored, answered):
    rid = await _insert(
        HOLDER_OWNER_ID, "Pat Lee", [scene["shared"]], scene["start"], scene["end"], stored
    )
    entry = {**_entry(scene), "reservation_id": str(rid)}
    resp = await _save(str(uuid.uuid4()), "admin", _conflict_409(entry), scene["mine"])
    (conflict,) = resp.json()["detail"]["conflicts"]
    assert conflict["purpose"] == answered
    assert conflict["owner_name"] == "Pat Lee"


async def test_a_user_gets_no_other_users_holder_named_when_visibility_cannot_be_read(scene):
    with patch(VISIBLE, new=AsyncMock(side_effect=VisibleDevicesUnavailable("status 503"))):
        resp = await _save(CALLER_ID, "user", _conflict_409(_entry(scene)), scene["mine"])
    assert resp.status_code == 409
    assert resp.json() == {"detail": {"message": MESSAGE, "conflicts": [_entry(scene)]}}


async def test_a_user_sees_their_own_holding_reservation_without_a_visibility_lookup(scene):
    own_holder = await _insert(
        CALLER_ID, "caller", [scene["shared"], uuid.uuid4()], scene["start"], scene["end"]
    )
    entry = {"reservation_id": str(own_holder), "device_id": str(scene["shared"]), "port": "eth1"}
    lookup = AsyncMock(return_value=set())
    with patch(VISIBLE, new=lookup):
        resp = await _save(CALLER_ID, "user", _conflict_409(entry), scene["mine"])
    assert resp.status_code == 409
    assert resp.json()["detail"]["conflicts"] == [
        {
            **entry,
            "purpose": "p",
            "owner_name": "caller",
            "start_time": _iso(scene["start"]),
            "end_time": _iso(scene["end"]),
        }
    ]
    lookup.assert_not_awaited()


async def test_a_holder_with_no_devices_is_named_only_when_the_caller_sees_some_device(scene):
    """The calendar hides every other user's reservation from a caller whose visible
    set is empty, a reservation with no devices included (RES-CAL-3)."""
    empty = await _insert(HOLDER_OWNER_ID, "Pat Lee", [], scene["start"], scene["end"])
    entry = {"reservation_id": str(empty), "device_id": str(scene["shared"]), "port": "eth2"}
    named = {
        **entry,
        "purpose": "p",
        "owner_name": "Pat Lee",
        "start_time": _iso(scene["start"]),
        "end_time": _iso(scene["end"]),
    }
    with patch(VISIBLE, new=AsyncMock(return_value=set())):
        resp = await _save(CALLER_ID, "user", _conflict_409(entry), scene["mine"])
    assert resp.json()["detail"]["conflicts"] == [entry]
    with patch(VISIBLE, new=AsyncMock(side_effect=VisibleDevicesUnavailable("status 503"))):
        resp = await _save(CALLER_ID, "user", _conflict_409(entry), scene["mine"])
    assert resp.json()["detail"]["conflicts"] == [entry]
    with patch(VISIBLE, new=AsyncMock(return_value={str(scene["shared"])})):
        resp = await _save(CALLER_ID, "user", _conflict_409(entry), scene["mine"])
    assert resp.json()["detail"]["conflicts"] == [named]


@pytest.mark.parametrize("role", ["user", "admin"])
async def test_a_failure_while_naming_leaves_cablings_409_as_it_was(scene, role, caplog):
    """A database error naming the holders must not turn the refusal into a 500, and
    its text reaches neither the answer nor the log; only its class name is logged."""
    cabling_detail = {"message": MESSAGE, "conflicts": [_entry(scene)]}
    with (
        patch(VISIBLE, new=AsyncMock(return_value={str(scene["shared"]), str(scene["other"])})),
        patch(
            "app.routers.reservations.reservations_by_ids",
            new=AsyncMock(side_effect=RuntimeError("secret-db-text")),
        ),
        caplog.at_level(logging.WARNING),
    ):
        resp = await _save(CALLER_ID, role, _conflict_409(_entry(scene)), scene["mine"])
    assert resp.status_code == 409
    assert resp.json() == {"detail": cabling_detail}
    assert "secret-db-text" not in resp.text
    assert "secret-db-text" not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize(
    "detail",
    [
        "Fork is archived",
        {"error": "fork_device_not_member", "device_ids": [str(uuid.uuid4())]},
        {"message": MESSAGE, "conflicts": []},
        {"message": MESSAGE, "conflicts": ["not an object"]},
    ],
)
async def test_any_other_409_is_relayed_as_cabling_sent_it(scene, detail):
    lookup = AsyncMock(return_value=set())
    with patch(VISIBLE, new=lookup):
        resp = await _save(
            CALLER_ID, "user", httpx.Response(409, json={"detail": detail}), scene["mine"]
        )
    assert resp.status_code == 409
    assert resp.json() == {"detail": detail}
    lookup.assert_not_awaited()
