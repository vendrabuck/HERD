"""`GET /{id}/owner-device-access` (RES-PATCH-16, issue #2169): which devices an admin may
add to another user's reservation, answered by the function the save's own judge uses.

The page marks a device the answer leaves out, and only such a device, so the answer and
the judge must agree on every id. `test_the_answer_and_every_save_agree_on_each_device`
asks the route, then the two saves that are judged (the PATCH and the fork canvas PUT),
over every kind of owner and caller and every way a read can fail, and holds each save
to what the answer said. A route or a judge that read its visibility or its role some
other way would answer differently in at least one of those rows.

The auth answer (`GET /internal/admins`) and inventory's answer
(`GET /device-groups/visible-devices`) are faked under httpx (respx), so the real role
and visibility readers run on both sides; the device reads of an add and the cabling
call are patched.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services import reservation_service
from app.services.reservation_service import (
    AddedDevicesNotVisibleToOwner,
    OwnerVisibilityUnavailable,
    _judge_added_devices_for_owner,
    owner_device_access,
)

from tests._harness import TestSessionLocal

SVC = "app.services.reservation_service"
ROUTER = "app.routers.reservations"
TOKEN = "owner-access-internal-token"
ADMINS_URL = f"{settings.auth_service_url}/internal/admins"
VISIBLE_URL = f"{settings.inventory_service_url}/device-groups/visible-devices"
ON_RESERVATION = uuid.UUID("00000000-0000-4000-8000-000000000001")
OWNER_SEES = uuid.UUID("00000000-0000-4000-8000-000000000003")
OWNER_SEES_TOO = uuid.UUID("00000000-0000-4000-8000-000000000002")
OUTSIDE = uuid.UUID("00000000-0000-4000-8000-000000000004")
UNKNOWN = uuid.UUID("00000000-0000-4000-8000-000000000005")
VISIBLE = [str(OWNER_SEES), str(OWNER_SEES_TOO)]
ADMIN_ROLES = ["admin", "superadmin"]
UNAVAILABLE = {
    "detail": "Could not verify the reservation owner's device access; the reservation was "
    "not changed. Retry the request."
}

UNREADABLE = [
    pytest.param(httpx.Response(503, json={"detail": "down"}), id="503"),
    pytest.param(httpx.Response(200, json={"unexpected": []}), id="wrong-shape"),
    pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
    pytest.param(httpx.ConnectError("refused"), id="transport"),
]


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)


class Upstreams:
    """The two reads behind the answer: auth's admin list and inventory's visible
    devices, each set to an answer or an exception."""

    def __init__(self, mock: respx.MockRouter):
        self.admins = mock.get(ADMINS_URL)
        self.visible = mock.get(VISIBLE_URL)
        self.set_admins([])
        self.set_visible(VISIBLE)

    @staticmethod
    def _set(route, answer) -> None:
        if isinstance(answer, Exception):
            route.mock(side_effect=answer)
        else:
            route.mock(return_value=answer)

    def set_admins(self, answer) -> None:
        if isinstance(answer, list):
            answer = httpx.Response(200, json=[str(a) for a in answer])
        self._set(self.admins, answer)

    def set_visible(self, answer) -> None:
        if isinstance(answer, list):
            answer = httpx.Response(200, json={"device_ids": answer})
        self._set(self.visible, answer)

    @property
    def calls(self) -> tuple[int, int]:
        return self.admins.call_count, self.visible.call_count


@pytest.fixture
def upstreams():
    with respx.mock(assert_all_called=False) as mock:
        yield Upstreams(mock)


async def _insert(
    owner: uuid.UUID, status: ReservationStatus = ReservationStatus.ACTIVE
) -> uuid.UUID:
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
                status=status,
            )
        )
        await s.commit()
    return rid


def _caller(role: str, sub: uuid.UUID | None = None) -> dict:
    return {"sub": str(sub or uuid.uuid4()), "username": f"a-{role}", "role": role}


async def _ask(make_client, rid, caller) -> httpx.Response:
    async with make_client(caller) as client:
        return await client.get(f"/{rid}/owner-device-access")


# --- the route's answers -----------------------------------------------------------


@pytest.mark.parametrize("role", ["user", *ADMIN_ROLES])
async def test_the_owner_is_not_judged_and_nothing_is_read(make_client, upstreams, role):
    """Whatever the owner's own role, and with both upstreams down: `judged` false and
    not one word about anyone's devices."""
    upstreams.set_admins(httpx.Response(503))
    upstreams.set_visible(httpx.Response(503))
    owner = uuid.uuid4()
    resp = await _ask(make_client, await _insert(owner), _caller(role, owner))
    assert (resp.status_code, resp.json()) == (200, {"judged": False})
    assert upstreams.calls == (0, 0)


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_an_admin_owner_is_not_judged_and_their_devices_are_not_read(
    make_client, upstreams, role
):
    owner = uuid.uuid4()
    upstreams.set_admins([uuid.uuid4(), owner])
    resp = await _ask(make_client, await _insert(owner), _caller(role))
    assert (resp.status_code, resp.json()) == (200, {"judged": False})
    assert upstreams.calls == (1, 0)
    assert upstreams.admins.calls[0].request.headers["X-Internal-Token"] == TOKEN


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_a_regular_owner_answers_exactly_the_devices_they_see(make_client, upstreams, role):
    """The owner's ids, sorted, read for the OWNER with the caller's own token, so
    inventory decides that this caller may ask about them."""
    owner = uuid.uuid4()
    resp = await _ask(make_client, await _insert(owner), _caller(role))
    assert (resp.status_code, resp.json()) == (
        200,
        {"judged": True, "device_ids": sorted(VISIBLE)},
    )
    assert upstreams.calls == (1, 1)
    asked = upstreams.visible.calls[0].request
    assert asked.url.params["user_id"] == str(owner)
    assert asked.headers["Authorization"] == "Bearer fake-token"


async def test_a_regular_owner_who_sees_nothing_is_judged_against_an_empty_list(
    make_client, upstreams
):
    """An empty list is an answer (every added device is refused), never `judged` false."""
    upstreams.set_visible([])
    resp = await _ask(make_client, await _insert(uuid.uuid4()), _caller("admin"))
    assert (resp.status_code, resp.json()) == (200, {"judged": True, "device_ids": []})


@pytest.mark.parametrize("status", list(ReservationStatus))
async def test_the_answer_does_not_depend_on_the_status(make_client, upstreams, status):
    resp = await _ask(make_client, await _insert(uuid.uuid4(), status), _caller("admin"))
    assert (resp.status_code, resp.json()["judged"]) == (200, True)


@pytest.mark.parametrize("answer", UNREADABLE)
async def test_an_unreadable_role_is_503_and_the_devices_are_not_read(
    make_client, upstreams, answer
):
    upstreams.set_admins(answer)
    resp = await _ask(make_client, await _insert(uuid.uuid4()), _caller("admin"))
    assert (resp.status_code, resp.json()) == (503, UNAVAILABLE)
    assert upstreams.calls == (1, 0)


async def test_no_internal_token_is_503_and_nothing_is_read(make_client, upstreams, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    resp = await _ask(make_client, await _insert(uuid.uuid4()), _caller("admin"))
    assert (resp.status_code, resp.json()) == (503, UNAVAILABLE)
    assert upstreams.calls == (0, 0)


@pytest.mark.parametrize("answer", UNREADABLE)
async def test_an_unreadable_visibility_is_503(make_client, upstreams, answer):
    upstreams.set_visible(answer)
    resp = await _ask(make_client, await _insert(uuid.uuid4()), _caller("admin"))
    assert (resp.status_code, resp.json()) == (503, UNAVAILABLE)


async def test_anyone_who_may_not_edit_the_reservation_gets_the_unknown_ids_404(
    make_client, upstreams
):
    """A regular user who does not own it, and an admin asking an id with no
    reservation: the same 404, with nothing read."""
    rid = await _insert(uuid.uuid4())
    stranger = await _ask(make_client, rid, _caller("user"))
    unknown = await _ask(make_client, uuid.uuid4(), _caller("admin"))
    assert (stranger.status_code, stranger.json()) == (404, {"detail": "Reservation not found"})
    assert (unknown.status_code, unknown.json()) == (stranger.status_code, stranger.json())
    assert upstreams.calls == (0, 0)


async def test_no_database_connection_is_held_while_the_owner_is_read(make_client, upstreams):
    """The session is closed before the first upstream read."""
    events: list[str] = []
    real_close = reservation_service.AsyncSession.close

    async def close(self):
        events.append("close")
        await real_close(self)

    async def role(owner_id):
        events.append("role")
        return True

    rid = await _insert(uuid.uuid4())
    with (
        patch.object(reservation_service.AsyncSession, "close", new=close),
        patch(f"{SVC}._owner_is_admin", new=role),
    ):
        resp = await _ask(make_client, rid, _caller("admin"))
    assert resp.json() == {"judged": False}
    assert events[:2] == ["close", "role"]


# --- the answer is the judge's ------------------------------------------------------


def _device(device_id) -> dict:
    return {
        "id": str(device_id),
        "name": "a device",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
    }


@pytest.fixture
def saves():
    """The parts of the two judged saves behind the judge, all of which accept."""

    async def fetch(ids, token):
        return [_device(d) for d in ids]

    cabling = AsyncMock(return_value=httpx.Response(200, json={"id": "f", "canvas_data": {}}))
    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(
            f"{SVC}._fetch_devices_best_effort",
            new=AsyncMock(side_effect=lambda ids: [_device(d) for d in ids]),
        ),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{ROUTER}._cabling_fork_call", new=cabling),
    ):
        yield


OWNER = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000bb")

# owner's active admin list entry, caller, inventory's answer
CASES = [
    pytest.param([], _caller("admin", OTHER), VISIBLE, id="user-owner-admin-caller"),
    pytest.param([], _caller("superadmin", OTHER), VISIBLE, id="user-owner-superadmin-caller"),
    pytest.param([], _caller("admin", OTHER), [], id="user-owner-sees-nothing"),
    pytest.param([OTHER], _caller("admin", OTHER), VISIBLE, id="only-the-caller-is-an-admin"),
    pytest.param([OWNER], _caller("admin", OTHER), VISIBLE, id="admin-owner-admin-caller"),
    pytest.param([OWNER], _caller("superadmin", OTHER), VISIBLE, id="admin-owner-superadmin"),
    pytest.param([OWNER], _caller("admin", OWNER), VISIBLE, id="admin-on-their-own"),
    pytest.param([OWNER], _caller("superadmin", OWNER), VISIBLE, id="superadmin-on-their-own"),
    pytest.param(httpx.Response(503), _caller("admin", OTHER), VISIBLE, id="unreadable-role"),
    pytest.param(
        [], _caller("admin", OTHER), httpx.Response(503), id="unreadable-visibility-user-owner"
    ),
    pytest.param(
        [OWNER],
        _caller("admin", OTHER),
        httpx.Response(503),
        id="unreadable-visibility-admin-owner",
    ),
    pytest.param(
        httpx.Response(503),
        _caller("admin", OWNER),
        httpx.Response(503),
        id="all-down-on-their-own",
    ),
]


def _visible_of_the_owner_only(visible: list[str]):
    """Inventory's answer when the owner is asked about; for anyone else (the admin
    calling, say) every device, so a side that asks about the wrong user shows."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["user_id"] == str(OWNER):
            return httpx.Response(200, json={"device_ids": visible})
        return httpx.Response(200, json={"device_ids": [str(OUTSIDE), str(UNKNOWN), *VISIBLE]})

    return answer


def _expected_save(answer: httpx.Response, device: uuid.UUID) -> int:
    """What the page's own rule reads from the answer for a save that adds `device`."""
    if answer.status_code == 503:
        return 200 if device == ON_RESERVATION else 503
    body = answer.json()
    addable = not body["judged"] or device == ON_RESERVATION or str(device) in body["device_ids"]
    return 200 if addable else 403


@pytest.mark.parametrize("admins, caller, visible", CASES)
async def test_the_answer_and_every_save_agree_on_each_device(
    make_client, upstreams, saves, admins, caller, visible
):
    """For each device: the status the answer predicts is the one the PATCH and the fork
    canvas PUT give. A fresh reservation per save, so no save changes the next one's
    stored set."""
    upstreams.set_admins(admins)
    if isinstance(visible, list):
        upstreams.visible.mock(side_effect=_visible_of_the_owner_only(visible))
    else:
        upstreams.set_visible(visible)
    answer = await _ask(make_client, await _insert(OWNER), caller)
    predicted, patched, drafted = {}, {}, {}
    for device in (ON_RESERVATION, OWNER_SEES, OWNER_SEES_TOO, OUTSIDE, UNKNOWN):
        predicted[device] = _expected_save(answer, device)
        rid = await _insert(OWNER)
        async with make_client(caller) as client:
            draft = await client.put(
                f"/{rid}/fork/canvas",
                json={"canvas_data": {"nodes": [{"data": {"device": {"id": str(device)}}}]}},
            )
            edit = await client.patch(
                f"/{rid}", json={"device_ids": [str(ON_RESERVATION), str(device)]}
            )
        drafted[device] = draft.status_code
        patched[device] = edit.status_code
    assert patched == predicted
    assert drafted == predicted


async def test_the_judge_accepts_every_id_of_the_answer_and_refuses_every_other():
    """The same at the judge itself, with a reader of its own: each visible id passes as
    an addition, and every other id is refused, alone or beside visible ones."""
    reservation = Reservation(id=uuid.uuid4(), user_id=OWNER, device_ids=[ON_RESERVATION])
    reader = AsyncMock(return_value=set(VISIBLE))
    with patch(f"{SVC}._owner_is_admin", new=AsyncMock(return_value=False)):
        answered = await owner_device_access(reservation, OTHER, reader)
        assert answered == set(VISIBLE)
        everything = [uuid.UUID(d) for d in answered]
        await _judge_added_devices_for_owner(
            reservation, OTHER, [ON_RESERVATION, *everything], reader
        )
        for refused in (OUTSIDE, UNKNOWN):
            for ids in ([refused], [*everything, refused]):
                with pytest.raises(AddedDevicesNotVisibleToOwner):
                    await _judge_added_devices_for_owner(reservation, OTHER, ids, reader)


async def test_no_reader_is_no_answer():
    reservation = Reservation(id=uuid.uuid4(), user_id=OWNER, device_ids=[ON_RESERVATION])
    with (
        patch(f"{SVC}._owner_is_admin", new=AsyncMock(return_value=False)),
        pytest.raises(OwnerVisibilityUnavailable),
    ):
        await owner_device_access(reservation, OTHER, None)
