"""PATCH /{id} with a changed device set: whose sight of which device it asks about
(issue #2281, RES-PATCH-7, RES-PATCH-6).

A device the reservation holds may stay, and any device may leave, whatever the caller
can see now; only a device the change adds must be visible. Every test runs the real
route against an inventory answered by respx under httpx that omits, as the real one
does, each device a regular user cannot see. The reservation holds KEPT, which its owner
can no longer see, and SEEN, which they can.

The second half is the same reservation given a later end (RES-PATCH-4): each held
device is judged by its own record, and a refusal has one entry per refused device, of
one of the two shapes of RES-CONFLICT-6.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.services import reservation_service as svc
from app.services.reservation_service import INVENTORY_ANSWER_UNUSABLE
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

Session = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
INV = settings.inventory_service_url
TOKEN = "internal-token-2281"
OWNER, OTHER, ADMIN = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
KEPT, SEEN, NEW, HIDDEN, UNKNOWN = (str(uuid.UUID(int=n)) for n in (0xA, 0xB, 0xC, 0xD, 0xE))
DYNAMIC_TEMPLATE = str(uuid.uuid4())

ACTIVE, PENDING = ReservationStatus.ACTIVE, ReservationStatus.PENDING
EDITABLE = pytest.mark.parametrize("status", [ACTIVE, PENDING], ids=lambda s: s.value)
NO_ACCESS = {"detail": "You do not have access to one or more requested devices"}
OWNER_NO_ACCESS = {
    "detail": "The reservation's owner does not have access to one or more of the devices "
    "being added"
}

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _record(device_id: str, **fields) -> dict:
    return {
        "id": device_id,
        "name": f"name-of-{device_id[-1]}",
        "topology_type": "PHYSICAL",
        "template_id": str(uuid.UUID(int=0xF)),
        "status": "AVAILABLE",
        "exclusive": True,
        **fields,
    }


class Inventory:
    """Inventory as the PATCH meets it: what the owner sees, and which reads fail."""

    def __init__(self, router):
        self.router = router
        self.devices = {d: _record(d) for d in (KEPT, SEEN, NEW, HIDDEN)}
        self.seen_by_owner = {SEEN, NEW}
        self.down: set[str] = set()
        self.asked: list[str] = []
        self.on_read = None
        router.get(f"{INV}/device-groups/visible-devices").mock(side_effect=self._visible)
        router.post(f"{INV}/devices/batch").mock(side_effect=self._batch)
        router.route(method="GET", url__regex=rf"{INV}/devices/[^/]+/internal").mock(
            side_effect=self._internal
        )
        router.get(f"{settings.auth_service_url}/internal/admins").respond(json=[str(ADMIN)])

    async def _read(self, name: str) -> httpx.Response | None:
        self.asked.append(name)
        if self.on_read is not None:
            await self.on_read(name)
        return httpx.Response(503) if name in self.down else None

    async def _visible(self, request):
        return await self._read("visible") or httpx.Response(
            200, json={"device_ids": sorted(self.seen_by_owner & set(self.devices))}
        )

    async def _batch(self, request):
        ids = json.loads(request.content)["device_ids"]
        everything = request.headers["Authorization"] == "Bearer admin-jwt"
        sight = set(self.devices) if everything else self.seen_by_owner
        items = [self.devices[d] for d in ids if d in sight and d in self.devices]
        return await self._read("batch") or httpx.Response(200, json={"items": items})

    async def _internal(self, request):
        assert request.headers["X-Internal-Token"] == TOKEN
        device = self.devices.get(request.url.path.split("/")[-2])
        return await self._read("system") or (
            httpx.Response(200, json=device) if device else httpx.Response(404)
        )


@pytest.fixture
def inventory():
    with (
        respx.mock(assert_all_called=False) as router,
        patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._release_exclusive_devices_best_effort", new=AsyncMock()) as release,
        patch(f"{SVC}._hold_added_devices_after_edit", new=AsyncMock()),
        # Reads the added devices again after the commit; other files pin it.
        patch(f"{SVC}._report_overlaps_after_exclusive_flip", new=AsyncMock()),
    ):
        inv = Inventory(router)
        inv.release = release
        yield inv


async def _insert(status=ACTIVE, names=None, instance=False, topology_id=None) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    start = now + timedelta(days=1) if status == PENDING else now - timedelta(hours=1)
    async with Session() as s:
        row = Reservation(
            user_id=OWNER,
            owner_name="owner",
            topology_id=topology_id,
            topology_type=TopologyType.PHYSICAL,
            purpose="issue 2281",
            start_time=start,
            end_time=start + timedelta(hours=4),
            status=status,
        )
        names = names or {KEPT: "kept-when-booked", SEEN: "seen-when-booked"}
        row.devices = [
            ReservationDevice(device_id=uuid.UUID(d), device_name=n) for d, n in names.items()
        ]
        if instance:
            row.dynamic_requests = [
                ReservationDynamicRequest(template_id=uuid.UUID(DYNAMIC_TEMPLATE))
            ]
        s.add(row)
        await s.commit()
        return row.id


async def _patch(rid, device_ids, caller=OWNER, role="user", sessions=None, **fields):
    body = {"device_ids": device_ids, **fields}
    return await _call("PATCH", f"/{rid}", caller, role, sessions, json=body)


async def _call(method, path, caller=OWNER, role="user", sessions=None, **request):
    async def _get_db():
        async with Session() as session:
            if sessions is not None:
                sessions.append(session)
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(caller),
        "username": "caller",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=f"{role}-jwt"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.request(method, path, **request)


async def _stored(rid) -> dict[str, str | None]:
    async with Session() as s:
        rows = await s.execute(
            select(ReservationDevice.device_id, ReservationDevice.device_name).where(
                ReservationDevice.reservation_id == rid
            )
        )
        return {str(d): n for d, n in rows}


async def _assert_unchanged(rid, inventory):
    assert await _stored(rid) == {KEPT: "kept-when-booked", SEEN: "seen-when-booked"}
    async with Session() as s:
        assert (await s.execute(select(OutboxEvent.subject))).scalars().all() == []
    inventory.release.assert_not_awaited()


# --- a change that adds nothing ----------------------------------------------------------


@EDITABLE
async def test_a_device_leaves_while_a_kept_one_is_hidden(inventory, status):
    rid = await _insert(status)
    resp = await _patch(rid, [KEPT])
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_ids"] == [KEPT]
    # The name the kept device has now is one its owner cannot read.
    assert "name-of-" not in resp.text
    assert await _stored(rid) == {KEPT: "kept-when-booked"}
    assert inventory.asked == []
    if status == ACTIVE:
        assert inventory.release.await_args.args[:2] == (rid, [uuid.UUID(SEEN)])


@EDITABLE
@pytest.mark.parametrize("fields", [{}, {"purpose": "again"}], ids=["alone", "with-purpose"])
async def test_the_same_set_is_kept_while_one_of_it_is_hidden(inventory, status, fields):
    rid = await _insert(status)
    resp = await _patch(rid, [SEEN, KEPT], **fields)
    assert resp.status_code == 200, resp.text
    assert set(await _stored(rid)) == {KEPT, SEEN}
    assert inventory.asked == []


@EDITABLE
async def test_the_hidden_device_itself_leaves(inventory, status):
    rid = await _insert(status)
    resp = await _patch(rid, [SEEN])
    assert resp.status_code == 200, resp.text
    assert await _stored(rid) == {SEEN: "seen-when-booked"}


@EDITABLE
async def test_a_device_leaves_while_a_kept_one_no_longer_exists(inventory, status):
    del inventory.devices[KEPT]
    rid = await _insert(status)
    resp = await _patch(rid, [KEPT])
    assert resp.status_code == 200, resp.text
    assert set(await _stored(rid)) == {KEPT}


@EDITABLE
async def test_a_device_leaves_while_inventory_answers_nothing(inventory, status):
    inventory.down = {"visible", "batch", "system"}
    rid = await _insert(status)
    resp = await _patch(rid, [KEPT])
    assert resp.status_code == 200, resp.text
    assert set(await _stored(rid)) == {KEPT}


async def test_a_device_leaves_a_set_whose_types_already_differ(inventory):
    """The type rule is asked of what an edit adds to: a removal cannot mix types."""
    inventory.devices[KEPT]["topology_type"] = "CLOUD"
    rid = await _insert(names={KEPT: "kept", SEEN: "seen", NEW: "new"})
    resp = await _patch(rid, [KEPT, SEEN])
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("down", [False, True], ids=["answers", "down"])
async def test_the_owners_removal_names_only_a_nameless_device_they_can_read(inventory, down):
    """RES-CREATE-24's missing names: the hidden device stays nameless, and a read that
    fails names nothing and refuses nothing."""
    inventory.down = {"batch"} if down else set()
    rid = await _insert(names={KEPT: None, SEEN: None, NEW: "new-when-booked"})
    resp = await _patch(rid, [KEPT, SEEN])
    assert resp.status_code == 200, resp.text
    assert await _stored(rid) == {KEPT: None, SEEN: None if down else f"name-of-{SEEN[-1]}"}
    assert inventory.asked == ["batch"]


async def test_an_admins_removal_names_nothing(inventory):
    """An admin's read says nothing about what the owner may still see (RES-CREATE-24)."""
    rid = await _insert(names={KEPT: None, SEEN: None, NEW: "new-when-booked"})
    resp = await _patch(rid, [KEPT, SEEN], caller=ADMIN, role="admin")
    assert resp.status_code == 200, resp.text
    assert await _stored(rid) == {KEPT: None, SEEN: None}
    assert inventory.asked == []


# --- a change that adds ------------------------------------------------------------------


@EDITABLE
@pytest.mark.parametrize("new_set", [[KEPT, SEEN, NEW], [KEPT, NEW]], ids=["add", "replace"])
async def test_a_visible_device_joins_while_a_kept_one_is_hidden(inventory, status, new_set):
    rid = await _insert(status)
    resp = await _patch(rid, new_set)
    assert resp.status_code == 200, resp.text
    assert "name-of-" not in resp.text
    stored = await _stored(rid)
    assert set(stored) == set(new_set)
    assert stored[KEPT] == "kept-when-booked"
    assert inventory.asked == ["visible", "batch", "system"]


async def test_a_kept_hidden_device_with_no_name_stays_nameless_through_an_add(inventory):
    """It is read as the system for its type alone: what it is called now is not the
    owner's to read, and a kept name is answered to them once the reservation ends."""
    rid = await _insert(names={KEPT: None, SEEN: None})
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 200, resp.text
    assert await _stored(rid) == {
        KEPT: None,
        SEEN: f"name-of-{SEEN[-1]}",
        NEW: f"name-of-{NEW[-1]}",
    }


@EDITABLE
@pytest.mark.parametrize("beside", [[], [NEW]], ids=["alone", "beside-a-visible-one"])
@pytest.mark.parametrize("kept", [[KEPT, SEEN], [KEPT], [SEEN]], ids=["both", "hidden", "seen"])
async def test_an_added_device_the_caller_cannot_see_reads_as_one_that_does_not_exist(
    inventory, status, beside, kept
):
    rid = await _insert(status)
    answers = [await _patch(rid, [*kept, *beside, added]) for added in (HIDDEN, UNKNOWN)]
    assert [(r.status_code, r.json()) for r in answers] == [(403, NO_ACCESS)] * 2
    # The two are told apart by nothing: refused on the one read, before the device read.
    assert inventory.asked == ["visible", "visible"]
    await _assert_unchanged(rid, inventory)


async def test_a_device_taken_off_is_an_add_when_it_comes_back(inventory):
    rid = await _insert()
    assert (await _patch(rid, [SEEN])).status_code == 200
    resp = await _patch(rid, [SEEN, KEPT])
    assert (resp.status_code, resp.json()) == (403, NO_ACCESS)
    assert set(await _stored(rid)) == {SEEN}


@pytest.mark.parametrize("added", [HIDDEN, UNKNOWN], ids=["hidden", "unknown"])
async def test_with_no_visibility_answer_an_add_is_refused_by_the_device_read(inventory, added):
    """The refusal names the added device the caller sent, never the kept one."""
    inventory.down = {"visible"}
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, added])
    assert (resp.status_code, resp.json()) == (
        400,
        {
            "detail": f"Device {added} not found in inventory",
            "missing_device_ids": [added],
        },
    )
    await _assert_unchanged(rid, inventory)
    assert (await _patch(rid, [KEPT, SEEN, NEW])).status_code == 200


async def test_with_no_device_answer_an_add_is_503(inventory):
    inventory.down = {"visible", "batch"}
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact inventory service: HTTP 503"}
    await _assert_unchanged(rid, inventory)


# --- live edit: what a Commit sends, for a kept device the canvas draws or does not --------


@pytest.mark.parametrize("canvas", [[KEPT, NEW], [NEW]], ids=["drawn", "undrawn"])
async def test_a_commit_that_keeps_a_hidden_device_goes_through(inventory, canvas):
    """A live-edit Commit names every booked device it keeps, the ones its canvas does
    not draw included: before the save with the devices it adds, after the save without
    the ones it takes off. The hidden one, on the canvas or not, refuses neither, so the
    save in between is never left without its change of the devices."""
    fork = inventory.router.post(url__regex=r".+/internal/forks/[^/]+/validate").respond(
        json={"valid": True, "invalid_edges": [], "device_ids": canvas}
    )
    rid = await _insert(topology_id=uuid.uuid4())
    added = await _patch(rid, [KEPT, SEEN, NEW])
    assert added.status_code == 200, added.text
    removed = await _patch(rid, [KEPT, NEW])
    assert removed.status_code == 200, removed.text
    assert set(await _stored(rid)) == {KEPT, NEW}
    assert [json.loads(c.request.content)["member_device_ids"] for c in fork.calls] == [
        [KEPT, SEEN, NEW],
        [KEPT, NEW],
    ]


# --- the type of a kept device the caller cannot see ----------------------------------------


@pytest.mark.parametrize("added_type, status_code", [("PHYSICAL", 200), ("CLOUD", 400)])
async def test_an_add_is_judged_against_the_type_of_the_kept_hidden_device(
    inventory, added_type, status_code
):
    """KEPT alone stays, so its type is the only one the added device can differ from."""
    inventory.devices[NEW]["topology_type"] = added_type
    rid = await _insert()
    resp = await _patch(rid, [KEPT, NEW])
    assert resp.status_code == status_code, resp.text
    if status_code == 400:
        assert resp.json()["detail"].startswith(
            "All devices must share the same topology type. Found: "
        )
        assert KEPT not in resp.text and "name-of-" not in resp.text
        await _assert_unchanged(rid, inventory)


async def test_a_held_instance_hidden_from_the_caller_stays_out_of_the_type_rule(inventory):
    inventory.devices[KEPT] = _record(KEPT, topology_type="CLOUD", template_id=DYNAMIC_TEMPLATE)
    rid = await _insert(instance=True)
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 200, resp.text


async def test_an_add_is_503_while_the_kept_hidden_device_cannot_be_read(inventory):
    inventory.down = {"system"}
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Failed to contact inventory service: HTTP 503"}
    await _assert_unchanged(rid, inventory)


async def test_an_add_is_503_when_the_kept_hidden_devices_record_cannot_be_used(inventory):
    inventory.devices[KEPT]["topology_type"] = "NEITHER"
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert (resp.status_code, resp.json()) == (503, {"detail": INVENTORY_ANSWER_UNUSABLE})
    await _assert_unchanged(rid, inventory)


async def test_a_device_joins_while_a_kept_one_no_longer_exists(inventory):
    del inventory.devices[KEPT]
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 200, resp.text
    assert set(await _stored(rid)) == {KEPT, SEEN, NEW}


# --- who is asked, and in what order -------------------------------------------------------


@pytest.mark.parametrize("new_set", [[KEPT], [KEPT, SEEN, HIDDEN], [UNKNOWN]])
async def test_another_regular_user_gets_the_unknown_ids_404_whatever_they_name(inventory, new_set):
    """So the answer never says which devices someone else's reservation holds."""
    rid = await _insert()
    for target in (rid, uuid.uuid4()):
        resp = await _patch(target, new_set, caller=OTHER)
        assert (resp.status_code, resp.json()) == (404, {"detail": "Reservation not found"})
    assert inventory.asked == []
    await _assert_unchanged(rid, inventory)


async def test_an_admins_edit_keeps_what_the_owner_no_longer_sees_and_adds_what_they_see(inventory):
    rid = await _insert()
    refused = await _patch(rid, [KEPT, SEEN, HIDDEN], caller=ADMIN, role="admin")
    assert (refused.status_code, refused.json()) == (403, OWNER_NO_ACCESS)
    await _assert_unchanged(rid, inventory)
    added = await _patch(rid, [KEPT, SEEN, NEW], caller=ADMIN, role="admin")
    assert added.status_code == 200, added.text
    removed = await _patch(rid, [KEPT, NEW], caller=ADMIN, role="admin")
    assert removed.status_code == 200, removed.text
    assert set(await _stored(rid)) == {KEPT, NEW}


async def test_a_device_an_admin_added_without_sight_stays_and_leaves_for_the_owner(inventory):
    """An owner who was an admin when HIDDEN joined, and is a regular user now."""
    rid = await _insert(names={HIDDEN: "hidden", SEEN: "seen"})
    assert (await _patch(rid, [HIDDEN])).status_code == 200
    assert (await _patch(rid, [HIDDEN, NEW])).status_code == 200
    assert (await _patch(rid, [NEW])).status_code == 200
    assert set(await _stored(rid)) == {NEW}


async def test_a_kept_device_taken_off_meanwhile_does_not_come_back_unseen(inventory):
    """KEPT is held when the PATCH reads the row, so it is not judged as an add. Another
    edit takes it off during the device reads: the row is read again under its lock, and
    the PATCH keeps nothing (RES-PATCH-15)."""
    rid = await _insert()

    async def take_kept_off(name):
        if name == "batch":
            async with Session() as s:
                await s.execute(
                    delete(ReservationDevice).where(
                        ReservationDevice.reservation_id == rid,
                        ReservationDevice.device_id == uuid.UUID(KEPT),
                    )
                )
                await s.commit()

    inventory.on_read = take_kept_off
    resp = await _patch(rid, [KEPT, SEEN, NEW])
    assert resp.status_code == 409, resp.text
    assert set(await _stored(rid)) == {SEEN}


async def test_no_database_connection_is_held_while_the_callers_sight_is_read(inventory):
    """Inventory asks this service for the caller's held devices to answer that read."""
    held, sessions = [], []

    async def note(name):
        if name in ("visible", "batch"):
            held.append((name, sessions[-1].in_transaction()))

    inventory.on_read = note
    rid = await _insert()
    resp = await _patch(rid, [KEPT, SEEN, NEW], sessions=sessions)
    assert resp.status_code == 200, resp.text
    assert held == [("visible", False), ("batch", False)]


# --- a later end: each held device is judged by its own record ---------------------------

# Taken before the `inventory` fixture replaces it.
REPORT_OVERLAPS = svc._report_overlaps_after_exclusive_flip
H = timedelta(hours=1)
USER, AS_ADMIN = (OWNER, "user"), (ADMIN, "admin")
CALLERS = pytest.mark.parametrize(
    "who", [USER, AS_ADMIN, (ADMIN, "superadmin")], ids=["owner", "admin", "superadmin"]
)


async def _end(rid) -> datetime:
    async with Session() as s:
        return svc.to_utc_instant((await s.get(Reservation, rid)).end_time)


async def _book(device_id: str, start: datetime, end: datetime, request_id=None) -> uuid.UUID:
    """Another user's PENDING booking of the device; with `request_id`, of a dynamic
    request whose instance no result has attached yet."""
    async with Session() as s:
        row = Reservation(
            user_id=OTHER,
            owner_name="holder-name",
            topology_type=TopologyType.PHYSICAL,
            purpose="holder-purpose",
            start_time=start,
            end_time=end,
            status=PENDING,
        )
        if request_id is None:
            row.devices = [ReservationDevice(device_id=uuid.UUID(device_id), device_name="x")]
        else:
            row.dynamic_requests = [
                ReservationDynamicRequest(id=request_id, template_id=uuid.uuid4())
            ]
        s.add(row)
        await s.commit()
        return row.id


async def _extend(rid, who=USER, sessions=None, **fields):
    """A PATCH that ends the reservation ten hours later than it does."""
    later = (await _end(rid) + 10 * H).isoformat()
    return await _call("PATCH", f"/{rid}", *who, sessions, json={"end_time": later, **fields})


def _z(instant: datetime) -> str:
    return instant.isoformat().replace("+00:00", "Z")


def _with_times(device_id, start, end) -> dict:
    return {
        "device_id": device_id,
        "free_at": _z(end),
        "free_at_is_lower_bound": False,
        "busy": [{"start_time": _z(start), "end_time": _z(end)}],
    }


def _assert_refused(resp, conflicts: list[dict]):
    ids = [c["device_id"] for c in conflicts]
    assert resp.status_code == 409, resp.text
    assert resp.json() == {
        "detail": f"Time conflict: devices {ids} already reserved in the extended window",
        "conflicts": conflicts,
    }


BODIES = {
    "end-alone": {},
    "with-purpose": {"purpose": "longer"},
    "same-set": {"device_ids": [KEPT, SEEN]},
    "one-leaves": {"device_ids": [KEPT]},
    "the-booked-one-leaves": {"device_ids": [SEEN]},
    "one-joins": {"device_ids": [KEPT, SEEN, NEW]},
}


@EDITABLE
@pytest.mark.parametrize("who", [USER, (OTHER, "user"), AS_ADMIN], ids=["owner", "other", "admin"])
@pytest.mark.parametrize("exclusive", [False, True], ids=["shared", "exclusive"])
@pytest.mark.parametrize("sight", [False, True], ids=["hidden", "seen"])
@pytest.mark.parametrize("booked", [False, True], ids=["unbooked", "booked"])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
async def test_a_later_end_is_refused_for_a_booked_exclusive_device_alone(
    inventory, status, who, exclusive, sight, booked, body
):
    """The answer for every caller, sight, kind of device, and shape of the edit: the
    verdict follows the device's own record, and a refusal's entry RES-CONFLICT-6."""
    inventory.devices[KEPT]["exclusive"] = exclusive
    if sight:
        inventory.seen_by_owner.add(KEPT)
    rid = await _insert(status)
    old_end = await _end(rid)
    start, end = old_end + 2 * H, old_end + 4 * H
    if booked:
        await _book(KEPT, start, end)
    resp = await _extend(rid, who, **body)
    if who[0] == OTHER:
        assert (resp.status_code, resp.json()) == (404, {"detail": "Reservation not found"})
        assert inventory.asked == []
    elif booked and exclusive:
        times = sight or who == AS_ADMIN
        _assert_refused(resp, [_with_times(KEPT, start, end) if times else {"device_id": KEPT}])
        assert "holder-" not in resp.text
    else:
        assert resp.status_code == 200, resp.text
        assert await _end(rid) == old_end + 10 * H
        return
    assert await _end(rid) == old_end
    assert set(await _stored(rid)) == {KEPT, SEEN}


@EDITABLE
@pytest.mark.parametrize("booked", [False, True], ids=["unbooked", "booked"])
@pytest.mark.parametrize(
    ("who", "record"),
    [
        (USER, "down"),
        (USER, "gone"),
        (USER, {"exclusive": "no"}),
        (USER, {"request_id": "x"}),
        # An admin's own read leaves out only a device that is gone.
        (AS_ADMIN, "gone"),
    ],
    ids=["down", "gone", "exclusive-not-a-boolean", "request-id-not-an-id", "admin-gone"],
)
async def test_a_held_device_whose_record_cannot_be_read_is_judged_exclusive(
    inventory, status, who, booked, record
):
    """KEPT is shared, and no read says so: the batch leaves it out and the read as the
    system fails, finds nothing, or answers a record that cannot be used."""
    inventory.devices[KEPT]["exclusive"] = False
    if record == "down":
        inventory.down = {"system"}
    elif record == "gone":
        del inventory.devices[KEPT]
    else:
        inventory.devices[KEPT].update(record)
    rid = await _insert(status)
    old_end = await _end(rid)
    start, end = old_end + 2 * H, old_end + 4 * H
    if not booked:
        assert (await _extend(rid, who)).status_code == 200
        return
    await _book(KEPT, start, end)
    resp = await _extend(rid, who)
    _assert_refused(
        resp, [_with_times(KEPT, start, end) if who == AS_ADMIN else {"device_id": KEPT}]
    )
    assert await _end(rid) == old_end


@EDITABLE
@CALLERS
async def test_with_no_device_answer_a_later_end_judges_every_device_exclusive(
    inventory, status, who
):
    """The batch itself fails, so the caller's own read answered no device: a regular
    user reads no times, an admin all of them."""
    for device in (KEPT, SEEN):
        inventory.devices[device]["exclusive"] = False
    inventory.down = {"batch"}
    rid = await _insert(status)
    old_end = await _end(rid)
    start, end = old_end + 2 * H, old_end + 4 * H
    await _book(SEEN, start, end)
    resp = await _extend(rid, who)
    _assert_refused(resp, [{"device_id": SEEN} if who == USER else _with_times(SEEN, start, end)])
    assert inventory.asked == ["batch"]


@pytest.mark.parametrize("kept", ["shared", "exclusive", "down", "gone"])
async def test_one_hidden_device_leaves_the_verdict_on_another_as_it_is(inventory, kept):
    """SEEN is shared and booked, KEPT hidden and free: neither is a reason to refuse,
    whatever could be read of KEPT."""
    inventory.devices[SEEN]["exclusive"] = False
    inventory.devices[KEPT]["exclusive"] = kept == "exclusive"
    if kept == "down":
        inventory.down = {"system"}
    if kept == "gone":
        del inventory.devices[KEPT]
    rid = await _insert()
    old_end = await _end(rid)
    await _book(SEEN, old_end + 2 * H, old_end + 4 * H)
    resp = await _extend(rid)
    assert resp.status_code == 200, resp.text
    assert inventory.asked == ["batch", "system"]


async def test_a_refusal_over_two_devices_has_an_entry_for_each(inventory):
    rid = await _insert()
    old_end = await _end(rid)
    start, end = old_end + 2 * H, old_end + 4 * H
    for device in (KEPT, SEEN):
        await _book(device, start, end)
    refused = (await _extend(rid)).json()["conflicts"]
    assert sorted(refused, key=lambda c: c["device_id"]) == [
        {"device_id": KEPT},
        _with_times(SEEN, start, end),
    ]
    as_admin = (await _extend(rid, AS_ADMIN)).json()["conflicts"]
    assert sorted(as_admin, key=lambda c: c["device_id"]) == [
        _with_times(KEPT, start, end),
        _with_times(SEEN, start, end),
    ]


async def test_a_hidden_instance_device_is_held_by_the_booking_that_requested_it(inventory):
    """RES-CONFLICT-9 through the record read as the system: no ledger row names KEPT."""
    request_id = uuid.uuid4()
    inventory.devices[KEPT]["request_id"] = str(request_id)
    rid = await _insert()
    old_end = await _end(rid)
    await _book(KEPT, old_end + 2 * H, old_end + 4 * H, request_id=request_id)
    _assert_refused(await _extend(rid), [{"device_id": KEPT}])


@pytest.mark.parametrize("flips", [False, True], ids=["stays-shared", "made-exclusive"])
async def test_the_read_again_after_a_later_end_judges_a_hidden_device_by_its_record(
    inventory, caplog, flips
):
    """RES-CONFLICT-10 for an extension that keeps a hidden shared device: it is read
    again as it was read first, so it is reported when it became exclusive meanwhile and
    nothing is logged when it did not."""
    inventory.devices[KEPT]["exclusive"] = False
    rid = await _insert()
    old_end = await _end(rid)
    other = await _book(KEPT, old_end + 2 * H, old_end + 4 * H)

    async def flip(name):
        inventory.devices[KEPT]["exclusive"] = flips and inventory.asked.count("system") > 1

    inventory.on_read = flip
    with (
        patch(f"{SVC}._report_overlaps_after_exclusive_flip", new=REPORT_OVERLAPS),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        resp = await _extend(rid)
    assert resp.status_code == 200, resp.text
    assert inventory.asked == ["batch", "system"] * 2
    assert [
        (r.action, getattr(r, "other_reservation_id", None), getattr(r, "device_id", None))
        for r in caplog.records
    ] == ([("reservation_exclusive_hold_overlap", str(other), KEPT)] if flips else [])


async def test_no_database_connection_is_held_while_the_held_devices_are_read(inventory):
    held, sessions = [], []

    async def note(name):
        held.append((name, sessions[-1].in_transaction()))

    inventory.on_read = note
    rid = await _insert()
    old_end = await _end(rid)
    assert (await _extend(rid, sessions=sessions)).status_code == 200
    assert held == [("batch", False), ("system", False)]
    held.clear()
    asked = await _call(
        "POST",
        "/availability",
        *AS_ADMIN,
        sessions,
        json={
            "device_ids": [KEPT, UNKNOWN],
            "start_time": old_end.isoformat(),
            "end_time": (old_end + H).isoformat(),
            "exclude_reservation_id": str(rid),
        },
    )
    assert asked.status_code == 200, asked.text
    assert held == [("batch", False), ("system", False)]


# The judge itself, `judged_devices_or_all_exclusive`, over what each read answers.
JUDGED = [
    # KEPT's kind, what fails, then: judged exclusive, answered, unread
    ("shared", set(), {SEEN}, {SEEN}, set()),
    ("exclusive", set(), {KEPT, SEEN}, {SEEN}, set()),
    ("shared", {"system"}, {KEPT, SEEN}, {SEEN}, {KEPT}),
    ("gone", set(), {KEPT, SEEN}, {SEEN}, {KEPT}),
    ("shared", {"batch"}, {KEPT, SEEN}, set(), {KEPT, SEEN}),
]


@pytest.mark.parametrize(("kind", "down", "exclusive", "answered", "unread"), JUDGED)
async def test_the_judge_reads_each_device_from_the_callers_answer_or_its_own_record(
    inventory, kind, down, exclusive, answered, unread
):
    request_id = uuid.uuid4()
    inventory.devices[KEPT].update(exclusive=kind == "exclusive", request_id=str(request_id))
    if kind == "gone":
        del inventory.devices[KEPT]
    inventory.down = down
    judged = await svc.judged_devices_or_all_exclusive(
        [uuid.UUID(KEPT), uuid.UUID(SEEN)], "user-jwt"
    )
    assert judged == svc.JudgedDevices(
        exclusive, {} if KEPT in unread else {KEPT: request_id}, answered, unread
    )


async def test_the_judge_takes_a_record_that_does_not_say_exclusive_as_exclusive(inventory):
    """In either read: SEEN's record comes from the batch, KEPT's from the read as the
    system."""
    for device in (KEPT, SEEN):
        del inventory.devices[device]["exclusive"]
    judged = await svc.judged_devices_or_all_exclusive(
        [uuid.UUID(KEPT), uuid.UUID(SEEN)], "user-jwt"
    )
    assert judged == svc.JudgedDevices({KEPT, SEEN}, {}, {SEEN}, set())


async def test_a_batch_answer_with_an_unusable_record_judges_every_device_exclusive(inventory):
    """A record in the batch's answer that cannot be used fails the batch: nothing more is
    read, and a regular user's refusal has no times."""
    for device in (KEPT, SEEN):
        inventory.devices[device]["exclusive"] = False
    inventory.devices[SEEN]["exclusive"] = "no"
    rid = await _insert()
    old_end = await _end(rid)
    await _book(KEPT, old_end + 2 * H, old_end + 4 * H)
    _assert_refused(await _extend(rid), [{"device_id": KEPT}])
    assert inventory.asked == ["batch"]


async def test_the_judge_asks_nothing_as_the_system_when_the_callers_read_answers(inventory):
    judged = await svc.judged_devices_or_all_exclusive([uuid.UUID(SEEN)], "user-jwt")
    assert judged == svc.JudgedDevices({SEEN}, {}, {SEEN}, set())
    assert inventory.asked == ["batch"]


# --- the neighbours of a later end, over the same hidden, shared, booked device ----------


async def test_the_neighbouring_questions_about_a_hidden_booked_device(inventory):
    """Availability refuses the question, the calendar leaves the reservation out, a
    booking that names the device is refused, and a change of the set that keeps it reads
    no booking."""
    inventory.devices[KEPT]["exclusive"] = False
    rid = await _insert()
    old_end = await _end(rid)
    window = {
        "start_time": (old_end + H).isoformat(),
        "end_time": (old_end + 5 * H).isoformat(),
    }
    await _book(KEPT, old_end - H, old_end + 4 * H)
    asked = await _call("POST", "/availability", json={"device_ids": [KEPT], **window})
    assert (asked.status_code, asked.json()) == (403, NO_ACCESS)
    created = await _call("POST", "/", json={"device_ids": [KEPT], **window})
    assert (created.status_code, created.json()) == (403, NO_ACCESS)
    span = {"range_start": (old_end - 9 * H).isoformat(), "range_end": window["end_time"]}
    calendar = await _call("GET", "/calendar", params=span)
    assert (calendar.status_code, calendar.json()) == (200, [])
    kept = await _patch(rid, [KEPT])
    assert kept.status_code == 200, kept.text
    assert set(await _stored(rid)) == {KEPT}
