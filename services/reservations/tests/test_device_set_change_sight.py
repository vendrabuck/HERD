"""PATCH /{id} with a changed device set: whose sight of which device it asks about
(issue #2281, RES-PATCH-7, RES-PATCH-6).

A device the reservation holds may stay, and any device may leave, whatever the caller
can see now; only a device the change adds must be visible. Every test runs the real
route against an inventory answered by respx under httpx that omits, as the real one
does, each device a regular user cannot see. The reservation holds KEPT, which its owner
can no longer see, and SEEN, which they can.
"""

import json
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
        return await ac.patch(f"/{rid}", json={"device_ids": device_ids, **fields})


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
