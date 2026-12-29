"""An admin's fork canvas draft of another user's reservation names only devices the
OWNER can see (RES-FORK-4, issue #2164).

`PUT /{id}/fork/canvas` (the editor's autosave of the draft) judges, for an admin or
superadmin who is not the reservation's owner, every device the canvas names that is
not already on the reservation, by the PATCH's rule (`_judge_added_devices_for_owner`,
RES-PATCH-7): an owner who is an active admin or superadmin is not judged; for any
other owner a device outside their visibility is 403; a role or visibility read that
cannot be answered is 503. A refusal calls cabling not at all, so nothing is stored.
The owner's own draft, an admin's draft of their own reservation, and a draft naming
only devices already on the reservation read nothing.

The auth answer is faked under httpx (respx), so the real `_owner_is_admin` runs; the
visibility lookup and the cabling call are patched.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import VisibleDevicesUnavailable
from app.services.reservation_service import fork_canvas_device_ids
from sqlalchemy import select

from tests._harness import TestSessionLocal

ROUTER = "app.routers.reservations"
TOKEN = "canvas-role-read-internal-token"
ADMINS_URL = f"{settings.auth_service_url}/internal/admins"
ON_RESERVATION = uuid.uuid4()
OWNER_SEES = uuid.uuid4()
OUTSIDE_EVERY_GROUP = uuid.uuid4()
ADMIN_ROLES = ["admin", "superadmin"]
OWNER_CANNOT_SEE = (
    "The reservation's owner does not have access to one or more of the devices being added"
)
UNAVAILABLE = (
    "Could not verify the reservation owner's device access; the reservation was not "
    "changed. Retry the request."
)
STORED = {"id": "fork-1", "canvas_data": {"nodes": []}}


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)


@pytest.fixture
def auth():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def upstream():
    """The owner's visibility (the device on the reservation and one more) and
    cabling's loose PUT, answering 200."""
    visibility = AsyncMock(return_value={str(ON_RESERVATION), str(OWNER_SEES)})
    cabling = AsyncMock(return_value=httpx.Response(200, json=STORED))
    with (
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=visibility),
        patch(f"{ROUTER}._cabling_fork_call", new=cabling),
    ):
        yield visibility, cabling


def _node(device_id, node_id: str | None = None) -> dict:
    did = str(device_id)
    return {
        "id": node_id or f"n-{did[:8]}",
        "type": "deviceNode",
        "position": {"x": 0, "y": 0},
        "data": {"device": {"id": did, "name": f"dev-{did[:8]}"}},
    }


def _canvas(*device_ids) -> dict:
    return {"nodes": [_node(d) for d in device_ids], "edges": []}


async def _insert(owner: uuid.UUID) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=owner,
                owner_name="owner",
                device_ids=[ON_RESERVATION],
                topology_type=TopologyType.PHYSICAL,
                purpose="owner purpose",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=2),
                status=ReservationStatus.ACTIVE,
            )
        )
        await s.commit()
    return rid


async def _outbox_count() -> int:
    async with TestSessionLocal() as s:
        return len((await s.execute(select(OutboxEvent))).scalars().all())


def _caller(role: str, sub: uuid.UUID | None = None) -> dict:
    return {"sub": str(sub or uuid.uuid4()), "username": f"a-{role}", "role": role}


async def _put(make_client, rid, canvas, caller) -> httpx.Response:
    async with make_client(caller) as client:
        return await client.put(f"/{rid}/fork/canvas", json={"canvas_data": canvas})


# --- fork_canvas_device_ids --------------------------------------------------------


def test_canvas_device_ids_reads_each_device_nodes_id_in_order_with_duplicates():
    a, b = uuid.uuid4(), uuid.uuid4()
    canvas = {"nodes": [_node(a, "x"), _node(b, "y"), _node(a, "z")], "edges": [{"id": "e"}]}
    assert fork_canvas_device_ids(canvas) == [a, b, a]


def test_canvas_device_ids_parses_each_id_as_a_uuid():
    """An upper-case spelling names the same device as the canonical one."""
    a = uuid.uuid4()
    assert fork_canvas_device_ids({"nodes": [_node(str(a).upper())]}) == [a]


@pytest.mark.parametrize(
    "canvas",
    [
        pytest.param(None, id="no-canvas"),
        pytest.param([], id="canvas-not-an-object"),
        pytest.param({}, id="no-nodes"),
        pytest.param({"nodes": {"a": 1}}, id="nodes-not-a-list"),
        pytest.param({"nodes": ["text", 3, None]}, id="node-not-an-object"),
        pytest.param({"nodes": [{"id": "n"}]}, id="node-without-data"),
        pytest.param({"nodes": [{"data": "x"}]}, id="data-not-an-object"),
        pytest.param({"nodes": [{"data": {"device": "x"}}]}, id="device-not-an-object"),
        pytest.param({"nodes": [{"data": {"device": {"name": "d"}}}]}, id="device-without-id"),
        pytest.param({"nodes": [{"data": {"device": {"id": 7}}}]}, id="id-not-text"),
        pytest.param({"nodes": [{"data": {"device": {"id": "dev-1"}}}]}, id="id-not-a-uuid"),
        pytest.param(
            {"nodes": [{"type": "networkElementNode", "data": {"element": {"id": "e"}}}]},
            id="element-node",
        ),
    ],
)
def test_canvas_device_ids_names_no_device_for_a_malformed_canvas_or_node(canvas):
    assert fork_canvas_device_ids(canvas) == []


def test_canvas_device_ids_skips_a_malformed_node_and_reads_the_rest():
    a = uuid.uuid4()
    canvas = {"nodes": ["text", {"data": {"device": {"id": "dev-1"}}}, _node(a)]}
    assert fork_canvas_device_ids(canvas) == [a]


# --- PUT /{id}/fork/canvas, an admin on another user's reservation ------------------


@pytest.mark.parametrize("caller_role", ADMIN_ROLES)
async def test_an_admins_draft_naming_a_device_the_owner_cannot_see_is_403_and_stores_nothing(
    make_client, auth, upstream, caller_role
):
    visibility, cabling = upstream
    owner = uuid.uuid4()
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[]))
    rid = await _insert(owner)
    resp = await _put(
        make_client, rid, _canvas(ON_RESERVATION, OUTSIDE_EVERY_GROUP), _caller(caller_role)
    )
    assert (resp.status_code, resp.json()) == (403, {"detail": OWNER_CANNOT_SEE})
    assert admins.call_count == 1
    assert admins.calls[0].request.headers["X-Internal-Token"] == TOKEN
    visibility.assert_awaited_once_with(owner, "fake-token")
    cabling.assert_not_awaited()
    assert await _outbox_count() == 0


@pytest.mark.parametrize("caller_role", ADMIN_ROLES)
async def test_an_admins_draft_naming_only_devices_the_owner_can_see_is_stored(
    make_client, auth, upstream, caller_role
):
    visibility, cabling = upstream
    owner = uuid.uuid4()
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[]))
    rid = await _insert(owner)
    canvas = _canvas(ON_RESERVATION, OWNER_SEES)
    resp = await _put(make_client, rid, canvas, _caller(caller_role))
    assert (resp.status_code, resp.json()) == (200, STORED)
    assert admins.call_count == 1
    visibility.assert_awaited_once_with(owner, "fake-token")
    cabling.assert_awaited_once_with(
        "PUT",
        f"/internal/forks/{rid}/canvas",
        json_body={"canvas_data": canvas, "apply_by": ANY},
        timeout=ANY,
    )


@pytest.mark.parametrize("owner_role", ADMIN_ROLES)
async def test_an_admin_owners_draft_is_stored_whatever_its_devices_without_a_visibility_read(
    make_client, auth, upstream, owner_role
):
    """The owner is on auth's list of active admins and superadmins (a superadmin, or
    another admin): their visibility is not read and the draft is stored."""
    visibility, cabling = upstream
    owner = uuid.uuid4()
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[str(owner)]))
    rid = await _insert(owner)
    resp = await _put(make_client, rid, _canvas(OUTSIDE_EVERY_GROUP), _caller("admin"))
    assert resp.status_code == 200, resp.text
    assert admins.call_count == 1
    visibility.assert_not_called()
    cabling.assert_awaited_once()


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.Response(503, json={"detail": "down"}), id="503"),
        pytest.param(httpx.Response(200, json={"admins": []}), id="not-a-list"),
        pytest.param(httpx.ConnectError("refused"), id="transport"),
    ],
)
async def test_an_unreadable_owner_role_refuses_the_draft_with_503(
    make_client, auth, upstream, answer
):
    visibility, cabling = upstream
    if isinstance(answer, Exception):
        auth.get(ADMINS_URL).mock(side_effect=answer)
    else:
        auth.get(ADMINS_URL).mock(return_value=answer)
    rid = await _insert(uuid.uuid4())
    resp = await _put(make_client, rid, _canvas(OWNER_SEES), _caller("admin"))
    assert (resp.status_code, resp.json()) == (503, {"detail": UNAVAILABLE})
    visibility.assert_not_called()
    cabling.assert_not_awaited()
    assert await _outbox_count() == 0


async def test_an_unreadable_owner_visibility_refuses_the_draft_with_503(
    make_client, auth, upstream
):
    visibility, cabling = upstream
    visibility.side_effect = VisibleDevicesUnavailable("status 503")
    auth.get(ADMINS_URL).mock(return_value=httpx.Response(200, json=[]))
    rid = await _insert(uuid.uuid4())
    resp = await _put(make_client, rid, _canvas(OWNER_SEES), _caller("superadmin"))
    assert (resp.status_code, resp.json()) == (503, {"detail": UNAVAILABLE})
    visibility.assert_awaited_once()
    cabling.assert_not_awaited()


# --- drafts that read nothing --------------------------------------------------------


@pytest.mark.parametrize("caller_role", ADMIN_ROLES)
async def test_an_admins_draft_naming_only_devices_on_the_reservation_reads_nothing(
    make_client, auth, upstream, caller_role
):
    """Devices already on the reservation, an element node, a malformed node, and no
    node at all: nothing is judged, so neither the role nor the visibility is read."""
    visibility, cabling = upstream
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(503))
    rid = await _insert(uuid.uuid4())
    canvas = {
        "nodes": [
            _node(ON_RESERVATION, "a"),
            _node(str(ON_RESERVATION).upper(), "b"),
            {"id": "el", "type": "networkElementNode", "data": {"element": {"id": "e"}}},
            {"id": "bad", "data": {"device": {"id": "not-a-uuid"}}},
        ]
    }
    first = await _put(make_client, rid, canvas, _caller(caller_role))
    empty = await _put(make_client, rid, {"nodes": []}, _caller(caller_role))
    assert [first.status_code, empty.status_code] == [200, 200]
    assert admins.call_count == 0
    visibility.assert_not_called()
    assert cabling.await_count == 2


@pytest.mark.parametrize("caller_role", ["user", *ADMIN_ROLES])
async def test_the_owners_own_draft_reads_nothing_whatever_its_devices(
    make_client, auth, upstream, caller_role
):
    """The owner (a regular user, an admin, or a superadmin) saving their own draft,
    even with a device outside every group: no role read, no visibility read."""
    visibility, cabling = upstream
    admins = auth.get(ADMINS_URL).mock(return_value=httpx.Response(503))
    owner = uuid.uuid4()
    rid = await _insert(owner)
    resp = await _put(
        make_client, rid, _canvas(OUTSIDE_EVERY_GROUP), _caller(caller_role, sub=owner)
    )
    assert resp.status_code == 200, resp.text
    assert admins.call_count == 0
    visibility.assert_not_called()
    cabling.assert_awaited_once()
