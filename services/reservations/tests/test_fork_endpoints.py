"""Router tests for the user-facing reservation fork endpoints (issue #25 P3a phase 3).

These cover the ownership/gating matrix and the cabling forwarding + error mapping.
The cabling HTTP calls are stubbed by patching the two service helpers the router
imports (_cabling_fork_call, _lazy_create_reservation_fork), so no cabling stack runs,
except in the lazy-create section at the end, which fakes only the network under httpx
(#1532). test_fork_and_wiring_routes.py does the same for every fork and wiring route.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, patch

import httpx
import pytest
import respx
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import (
    FORK_EDIT_REQUIRES_ACTIVE,
    FORK_SAVE_REQUIRES_ACTIVE,
    bearer_scheme,
)
from app.services import reservation_service
from app.services.upstream_failure import unreachable
from httpx import ASGITransport, AsyncClient

from tests._harness import TestSessionLocal, override_bearer, override_get_db
from tests._upstream_bodies import MARKER

OWNER_ID = str(uuid.uuid4())
OTHER_ID = str(uuid.uuid4())
ADMIN_ID = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


def _client_as(sub: str, role: str = "user") -> AsyncClient:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": sub,
        "username": "u",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _insert_reservation(
    *,
    owner: str = OWNER_ID,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    topology_id: uuid.UUID | None = None,
) -> uuid.UUID:
    async with TestSessionLocal() as db:
        res = Reservation(
            user_id=uuid.UUID(owner),
            owner_name="owner",
            device_ids=[str(uuid.uuid4())],
            topology_id=topology_id,
            topology_type=TopologyType.PHYSICAL,
            purpose="test",
            start_time=NOW - timedelta(hours=1),
            end_time=NOW + timedelta(hours=2),
            status=status,
        )
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return res.id


def _resp(status_code: int, json_body=None) -> httpx.Response:
    if json_body is None:
        return httpx.Response(status_code)
    return httpx.Response(status_code, json=json_body)


# --- GET /{id}/fork: ownership matrix -------------------------------------------------


@pytest.mark.asyncio
async def test_get_fork_owner_forwards_200():
    rid = await _insert_reservation()
    fork_body = {"id": str(uuid.uuid4()), "reservation_id": str(rid), "status": "ACTIVE"}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, fork_body)),
    ) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert resp.json() == fork_body
    # Issue #1008: the caller's own bearer rides along so cabling redacts hidden hops.
    call.assert_awaited_once_with("GET", f"/internal/forks/{rid}", on_behalf_of="Bearer fake-token")


@pytest.mark.asyncio
async def test_get_fork_forwards_l3_routes():
    """ADR 0014 phase 1 (issue #34): cabling's additive l3_routes field on the
    fork detail body passes through untouched, the same generic JSON relay
    test_get_fork_owner_forwards_200 already proves for the whole body."""
    rid = await _insert_reservation()
    device_id = str(uuid.uuid4())
    fork_body = {
        "id": str(uuid.uuid4()),
        "reservation_id": str(rid),
        "status": "ACTIVE",
        "l3_routes": [
            {
                "device_id": device_id,
                "destination": "10.0.0.0/24",
                "next_hop": None,
                "interface": "eth0",
                "virtual_router": None,
            }
        ],
    }
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, fork_body)),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert resp.json()["l3_routes"] == fork_body["l3_routes"]


@pytest.mark.asyncio
async def test_get_fork_other_user_404_and_no_cabling_call():
    rid = await _insert_reservation()
    with patch("app.routers.reservations._cabling_fork_call", new=AsyncMock()) as call:
        async with _client_as(OTHER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Reservation not found"
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_fork_admin_allowed_for_other_owner():
    rid = await _insert_reservation(owner=OWNER_ID)
    fork_body = {"reservation_id": str(rid), "status": "ACTIVE"}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, fork_body)),
    ):
        async with _client_as(ADMIN_ID, role="admin") as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200


# --- GET /{id}/fork: lazy-create semantics -------------------------------------------


@pytest.mark.asyncio
async def test_get_fork_lazy_creates_on_active_miss():
    topo = uuid.uuid4()
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE, topology_id=topo)
    created_body = {"reservation_id": str(rid), "status": "ACTIVE"}
    call = AsyncMock(side_effect=[_resp(404), _resp(200, created_body)])
    lazy = AsyncMock()
    with (
        patch("app.routers.reservations._cabling_fork_call", new=call),
        patch("app.routers.reservations._lazy_create_reservation_fork", new=lazy),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert resp.json() == created_body
    lazy.assert_awaited_once_with(rid, topo, OWNER_ID, ANY)
    assert call.await_count == 2


@pytest.mark.asyncio
async def test_get_fork_lazy_creates_with_no_parent_topology():
    """Case A: an ACTIVE reservation with topology_id NULL still lazy-creates a fork."""
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE, topology_id=None)
    call = AsyncMock(side_effect=[_resp(404), _resp(200, {"reservation_id": str(rid)})])
    lazy = AsyncMock()
    with (
        patch("app.routers.reservations._cabling_fork_call", new=call),
        patch("app.routers.reservations._lazy_create_reservation_fork", new=lazy),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    lazy.assert_awaited_once_with(rid, None, OWNER_ID, ANY)


@pytest.mark.asyncio
async def test_get_fork_lazy_create_rereads_on_behalf_of_caller():
    """Issue #1008: both fork reads (the miss and the re-read after lazy-create)
    carry the caller's bearer; the lazy-create itself is a plain service call."""
    rid = await _insert_reservation()
    call = AsyncMock(side_effect=[_resp(404), _resp(200, {"id": "f"})])
    with (
        patch("app.routers.reservations._cabling_fork_call", new=call),
        patch("app.routers.reservations._lazy_create_reservation_fork", new=AsyncMock()),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert [c.kwargs for c in call.await_args_list] == [
        {"on_behalf_of": "Bearer fake-token"},
        {"on_behalf_of": "Bearer fake-token"},
    ]


@pytest.mark.asyncio
async def test_get_fork_relays_cabling_visibility_503():
    """Cabling's fail-closed visibility 503 reaches the owner as a 503 with its
    wording, never as an unredacted body."""
    rid = await _insert_reservation()
    detail = "Could not verify device visibility; the fork was not returned. Retry the request."
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(503, {"detail": detail})),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_get_fork_ended_reservation_no_fork_404_and_no_lazy_create():
    rid = await _insert_reservation(status=ReservationStatus.COMPLETED, topology_id=uuid.uuid4())
    call = AsyncMock(return_value=_resp(404))
    lazy = AsyncMock()
    with (
        patch("app.routers.reservations._cabling_fork_call", new=call),
        patch("app.routers.reservations._lazy_create_reservation_fork", new=lazy),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Fork not found"
    lazy.assert_not_awaited()
    assert call.await_count == 1


@pytest.mark.asyncio
async def test_get_fork_reads_ended_reservation_when_fork_exists():
    """As-built read is allowed for a terminal reservation whose fork exists."""
    rid = await _insert_reservation(status=ReservationStatus.COMPLETED, topology_id=uuid.uuid4())
    body = {"reservation_id": str(rid), "status": "ARCHIVED"}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, body)),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ARCHIVED"


@pytest.mark.asyncio
async def test_get_fork_cabling_5xx_maps_to_503():
    rid = await _insert_reservation()
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(500, {"detail": "boom"})),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_get_fork_cabling_unreachable_maps_to_503():
    rid = await _insert_reservation()
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact cabling service: ConnectError"}


@pytest.mark.asyncio
async def test_get_fork_cabling_5xx_with_structured_json_relays_detail():
    """R4 review fix on 2ade362c: a 5xx body that IS structured JSON (e.g.
    cabling's L3 gate 503 {"error": "l3_config_unavailable"}) relays that detail
    instead of the generic "Cabling service is unavailable" message."""
    rid = await _insert_reservation()
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(503, {"detail": {"error": "l3_config_unavailable"}})),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json()["detail"] == {"error": "l3_config_unavailable"}


@pytest.mark.asyncio
async def test_get_fork_cabling_5xx_with_non_json_body_keeps_generic_message():
    """The generic "Cabling service is unavailable" message is kept ONLY when
    the 5xx body is not valid JSON at all (R4 review fix on 2ade362c)."""
    rid = await _insert_reservation()
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=httpx.Response(502, content=b"<html>bad gateway</html>")),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Cabling service is unavailable"


# --- PUT /{id}/fork/canvas -----------------------------------------------------------


@pytest.mark.asyncio
async def test_put_canvas_active_forwards():
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    ok = {"id": str(uuid.uuid4()), "valid": True, "invalid_edges": []}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, ok)),
    ) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {"nodes": []}})
    assert resp.status_code == 200
    assert resp.json() == ok
    call.assert_awaited_once_with(
        "PUT", f"/internal/forks/{rid}/canvas", json_body={"canvas_data": {"nodes": []}}
    )


@pytest.mark.asyncio
async def test_put_canvas_other_user_404_and_no_cabling_call():
    """A regular user who does not own the reservation gets the 404 an unknown id
    gets, and nothing reaches cabling (RES-FORK-4, issue #2164)."""
    rid = await _insert_reservation(owner=OWNER_ID)
    with patch("app.routers.reservations._cabling_fork_call", new=AsyncMock()) as call:
        async with _client_as(OTHER_ID) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {"nodes": []}})
            unknown = await ac.put(
                f"/{uuid.uuid4()}/fork/canvas", json={"canvas_data": {"nodes": []}}
            )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}
    assert (unknown.status_code, unknown.json()) == (resp.status_code, resp.json())
    call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_put_canvas_admin_allowed_for_other_owner(role):
    rid = await _insert_reservation(owner=OWNER_ID)
    ok = {"id": str(uuid.uuid4()), "valid": True, "invalid_edges": []}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, ok)),
    ) as call:
        async with _client_as(ADMIN_ID, role=role) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {"nodes": []}})
    assert resp.status_code == 200
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_put_canvas_non_active_409_pinned_wording():
    rid = await _insert_reservation(status=ReservationStatus.COMPLETED)
    with patch("app.routers.reservations._cabling_fork_call", new=AsyncMock()) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {}})
    assert resp.status_code == 409
    assert resp.json()["detail"] == FORK_EDIT_REQUIRES_ACTIVE
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_put_canvas_archived_409_passthrough():
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(409, {"detail": "Fork is archived and cannot be edited"})),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {}})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Fork is archived and cannot be edited"


@pytest.mark.asyncio
async def test_put_canvas_cabling_unreachable_503():
    """Mirrors the GET and save siblings: a transport failure maps to 503."""
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.put(f"/{rid}/fork/canvas", json={"canvas_data": {}})
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact cabling service: ConnectError"}


# --- POST /{id}/fork/save ------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_active_forwards_and_stamps_created_by():
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    async with TestSessionLocal() as db:
        reservation = await db.get(Reservation, rid)
        member_device_ids = [str(d) for d in reservation.device_ids]
    result = {"fork_id": str(uuid.uuid4()), "version_number": 2, "released": [], "built": []}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, result)),
    ) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})
    assert resp.status_code == 200
    call.assert_awaited_once_with(
        "POST",
        f"/internal/forks/{rid}/save",
        json_body={
            "canvas_data": {"nodes": []},
            "created_by": OWNER_ID,
            "member_device_ids": member_device_ids,
        },
        timeout=reservation_service._FORK_SAVE_TIMEOUT_SECONDS,
    )


@pytest.mark.asyncio
async def test_save_other_user_404_and_no_cabling_call():
    """A regular user who does not own the reservation gets the 404 an unknown id
    gets, nothing reaches cabling, and no event is written (RES-FORK-4, issue
    #2164)."""
    from app.models.outbox import OutboxEvent
    from sqlalchemy import func, select

    rid = await _insert_reservation(owner=OWNER_ID)
    with patch("app.routers.reservations._cabling_fork_call", new=AsyncMock()) as call:
        async with _client_as(OTHER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})
            unknown = await ac.post(
                f"/{uuid.uuid4()}/fork/save", json={"canvas_data": {"nodes": []}}
            )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Reservation not found"}
    assert (unknown.status_code, unknown.json()) == (resp.status_code, resp.json())
    call.assert_not_awaited()
    async with TestSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(OutboxEvent))).scalar() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_save_admin_allowed_for_other_owner_and_stamps_the_admin(role):
    rid = await _insert_reservation(owner=OWNER_ID)
    result = {"fork_id": str(uuid.uuid4()), "version_number": 2, "released": [], "built": []}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, result)),
    ) as call:
        async with _client_as(ADMIN_ID, role=role) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})
    assert resp.status_code == 200
    assert call.await_args.kwargs["json_body"]["created_by"] == ADMIN_ID


@pytest.mark.asyncio
async def test_save_forwards_at_fork_save_timeout_not_default():
    """Issue #759: the save forward must use the wider
    ``_FORK_SAVE_TIMEOUT_SECONDS`` (20s), not ``_cabling_fork_call``'s 10s
    default, since cabling's L3 save gate may run up to its own 12s deadline
    inside the locked reconcile. Mirrors
    test_validate_topology_connectivity_uses_20s_timeout for the validate
    path."""
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    result = {"fork_id": str(uuid.uuid4()), "version_number": 2, "released": [], "built": []}
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(200, result)),
    ) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})
    assert resp.status_code == 200
    assert call.call_args.kwargs["timeout"] == 20.0
    assert reservation_service._FORK_SAVE_TIMEOUT_SECONDS == 20.0


@pytest.mark.asyncio
async def test_save_non_active_409_pinned_wording():
    rid = await _insert_reservation(status=ReservationStatus.CANCELLED)
    with patch("app.routers.reservations._cabling_fork_call", new=AsyncMock()) as call:
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {}})
    assert resp.status_code == 409
    assert resp.json()["detail"] == FORK_SAVE_REQUIRES_ACTIVE
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_port_conflict_409_structured_passthrough():
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    structured = {
        "detail": {
            "error": "port_conflict",
            "conflicts": [{"reservation_id": str(uuid.uuid4()), "port": "eth0"}],
        }
    }
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(409, structured)),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {}})
    assert resp.status_code == 409
    # The structured detail dict is relayed verbatim, not stringified.
    assert resp.json()["detail"] == structured["detail"]


@pytest.mark.asyncio
async def test_save_membership_refused_409_structured_passthrough():
    """Cabling's endpoint-membership 409 (D2/D3 of the 2026-09-04 fix) relays to the
    user exactly like the other structured save 409s: same passthrough mechanism,
    proving the new error shape needs no special-casing on the reservations side."""
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    structured = {
        "detail": {
            "error": "fork_device_not_member",
            "device_ids": [str(uuid.uuid4())],
        }
    }
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(409, structured)),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {}})
    assert resp.status_code == 409
    assert resp.json()["detail"] == structured["detail"]


@pytest.mark.asyncio
async def test_save_cabling_unreachable_503():
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(side_effect=unreachable("cabling", httpx.ConnectError("refused"))),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {}})
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact cabling service: ConnectError"}


@pytest.mark.asyncio
async def test_save_stage_wiring_changed_failure_still_returns_200():
    """A staging failure must never turn a durable cabling save into a user error.

    Patches stage_wiring_changed in the ROUTER module namespace (the actual
    save-handler call site), not the service module: the existing staging-failure
    coverage patches app.services.reservation_service.stage_wiring_changed, which
    pins a different call site (_prune_removed_devices_from_fork), not this one.
    """
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    result = {
        "fork_id": str(uuid.uuid4()),
        "version_number": 3,
        "released": [],
        "built": [],
    }
    with (
        patch(
            "app.routers.reservations._cabling_fork_call",
            new=AsyncMock(return_value=_resp(200, result)),
        ),
        patch(
            "app.routers.reservations.stage_wiring_changed",
            new=AsyncMock(side_effect=RuntimeError("staging boom")),
        ) as staged,
        patch(
            "app.database.AsyncSession.rollback",
            new=AsyncMock(),
        ) as rollback,
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})

    assert resp.status_code == 200
    assert resp.json() == result
    staged.assert_awaited_once()
    rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_cabling_fork_call_sends_on_behalf_of_beside_internal_token(monkeypatch):
    """Issue #1008: the transport puts the forwarded bearer on InternalTokenAuth and
    leaves it unset for every other caller."""
    seen = []

    async def fake_call_service(*args, **kwargs):
        seen.append(kwargs["auth"])
        return _resp(200, {})

    monkeypatch.setattr(reservation_service, "call_service", fake_call_service)
    monkeypatch.setattr(reservation_service.settings, "internal_api_token", "tok")
    await reservation_service._cabling_fork_call(
        "GET", "/internal/forks/x", on_behalf_of="Bearer u"
    )
    await reservation_service._cabling_fork_call("POST", "/internal/forks/x/archive")
    assert [(a.token, a.on_behalf_of) for a in seen] == [("tok", "Bearer u"), ("tok", None)]


# --- A cabling 413 is the client's error, relayed as one (issue #1466) ----------------

_CABLING_413 = {
    "detail": [
        {"type": "body_too_large", "loc": ["body"], "msg": "Request body is larger than 1 bytes"}
    ]
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "suffix"), [("PUT", "fork/canvas"), ("POST", "fork/save")], ids=["canvas", "save"]
)
async def test_a_cabling_413_is_relayed_as_413_with_its_detail(method, suffix):
    """Cabling's fork routes take what reservations admitted plus the envelope
    (OPS-VALID-10); should one still answer 413 (a body re-serialized larger, a
    different MAX_REQUEST_BODY_BYTES there), the user gets that 413 and its item, never
    a 503 that says cabling is down."""
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    with patch(
        "app.routers.reservations._cabling_fork_call",
        new=AsyncMock(return_value=_resp(413, _CABLING_413)),
    ):
        async with _client_as(OWNER_ID) as ac:
            resp = await ac.request(method, f"/{rid}/{suffix}", json={"canvas_data": {}})
    assert resp.status_code == 413
    assert resp.json() == _CABLING_413


# --- The lazy create, unmocked (#1532, RES-FORK-5) ------------------------------------
#
# Nothing on the fork read's path between the router and the network is patched:
# get_reservation_fork, _lazy_create_reservation_fork, _cabling_fork_call, and
# call_service all run, and respx answers for cabling under httpx. What is replaced:
# the dependency overrides of get_db, get_current_user_payload, and bearer_scheme
# (_client_as, a fixed bearer `fake-token`), the internal token setting (the cabling
# fixture), and the directory's autouse patch of _fetch_transit_devices
# (tests/conftest.py), which this route does not call. The fork read answers 404 and
# then the fork, so a create that was not treated as refused shows as a 200.

LAZY_TOKEN = "lazy-create-internal-token"
FORKS_URL = f"{reservation_service.settings.cabling_service_url}/internal/forks"


@pytest.fixture
def cabling(monkeypatch):
    monkeypatch.setattr(reservation_service.settings, "internal_api_token", LAZY_TOKEN)
    with respx.mock(assert_all_called=False) as router:
        yield router


def _mock_fork_read(cabling, rid: uuid.UUID, fork_body: dict):
    return cabling.get(f"{FORKS_URL}/{rid}").mock(side_effect=[_resp(404), _resp(200, fork_body)])


async def _device_ids_of(rid: uuid.UUID) -> list[str]:
    async with TestSessionLocal() as db:
        return [str(d) for d in (await db.get(Reservation, rid)).device_ids]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_topology", [True, False], ids=["topology", "no-topology"])
@pytest.mark.parametrize(
    ("sub", "role"), [(OWNER_ID, "user"), (ADMIN_ID, "admin")], ids=["owner", "admin"]
)
@pytest.mark.parametrize("create_status", [200, 201])
async def test_lazy_create_posts_the_reservations_own_parent_topology_and_rereads(
    cabling, has_topology, sub, role, create_status
):
    """The create carries the reservation's parent topology, JSON null only when it has
    none, and its own devices. Another owner's ACTIVE reservation with a topology of
    its own is inserted first, so an admin load of the wrong row would send its values.
    Both fork reads carry the caller's bearer and the create carries none:
    `docs/specs/CONVENTIONS.md` (reservations) forwards it on the fork GET ONLY."""
    await _insert_reservation(owner=OTHER_ID, topology_id=uuid.uuid4())
    topology_id = uuid.uuid4() if has_topology else None
    rid = await _insert_reservation(topology_id=topology_id)
    fork_body = {"reservation_id": str(rid), "status": "ACTIVE"}
    read = _mock_fork_read(cabling, rid, fork_body)
    create = cabling.post(FORKS_URL).mock(return_value=_resp(create_status, {"id": "f"}))
    async with _client_as(sub, role) as ac:
        resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 200
    assert resp.json() == fork_body
    assert read.call_count == 2
    assert [c.request.headers.get("Authorization") for c in read.calls] == [
        "Bearer fake-token",
        "Bearer fake-token",
    ]
    assert create.call_count == 1
    sent = create.calls.last.request
    assert sent.headers["X-Internal-Token"] == LAZY_TOKEN
    assert "Authorization" not in sent.headers
    assert json.loads(sent.content) == {
        "reservation_id": str(rid),
        "parent_topology_id": str(topology_id) if has_topology else None,
        "parent_version_id": None,
        "created_by": OWNER_ID,
        "member_device_ids": await _device_ids_of(rid),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("create_status", [400, 404, 409, 422, 499, 500, 503])
async def test_a_refused_or_failed_lazy_create_answers_503_with_cablings_status(
    cabling, create_status
):
    """400 is the lowest refusal; the 409 RES-FORK-5 names is among them. The re-read
    would return the fork, so a refusal that fell through would answer 200. The detail
    names cabling's status only, never what cabling's body held."""
    rid = await _insert_reservation(topology_id=uuid.uuid4())
    _mock_fork_read(cabling, rid, {"reservation_id": str(rid)})
    cabling.post(FORKS_URL).mock(
        return_value=_resp(create_status, {"detail": f"fork create refused {MARKER}"})
    )
    async with _client_as(OWNER_ID) as ac:
        resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": f"Cabling fork-create returned {create_status}"}
    assert MARKER not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError],
    ids=lambda e: e.__name__,
)
async def test_a_lazy_create_that_cannot_reach_cabling_answers_503(cabling, error):
    """The three are all `httpx.TransportError`s, what RES-FORK-10 calls a transport
    failure. An httpx error outside TransportError (`DecodingError`) is not tried: no
    rule says what it becomes, so an `except` narrowed to TransportError passes here."""
    rid = await _insert_reservation(topology_id=uuid.uuid4())
    _mock_fork_read(cabling, rid, {"reservation_id": str(rid)})
    cabling.post(FORKS_URL).mock(side_effect=error(f"{MARKER} http://u:pw@cabling"))
    async with _client_as(OWNER_ID) as ac:
        resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": f"Failed to contact cabling service: {error.__name__}"}
    assert MARKER not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [s for s in ReservationStatus if s != ReservationStatus.ACTIVE],
    ids=lambda s: s.value,
)
async def test_a_fork_miss_outside_active_is_404_fork_not_found_with_no_create(cabling, status):
    rid = await _insert_reservation(status=status, topology_id=uuid.uuid4())
    read = _mock_fork_read(cabling, rid, {"reservation_id": str(rid)})
    create = cabling.post(FORKS_URL).mock(return_value=_resp(201, {"id": "f"}))
    async with _client_as(OWNER_ID) as ac:
        resp = await ac.get(f"/{rid}/fork")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Fork not found"}
    assert read.call_count == 1
    assert create.call_count == 0
