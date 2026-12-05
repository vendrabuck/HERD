"""Reservations writes device holds with one all-or-nothing inventory batch (issue #1351,
RES-HOLD-6, RES-HOLD-10, RES-HOLD-11, RES-CREATE-15).

Nothing between the route (or the service function) and the network is patched:
respx answers under httpx with `Inventory`, a fake of inventory's device table that
applies `POST /devices/status/batch` the way the real route does (every listed device
or none, 404 naming every unknown id) and can be told to refuse, to fail before
writing, or to write and then lose the answer (the unknown outcome: a timeout after
inventory committed). Each test asserts the fake's table, so "zero devices flipped"
is a fact about the devices, not about which calls were made.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import herd_common.retry as retry_module
import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.services.reservation_service import (
    INVENTORY_RESERVE_FAILED,
    _hold_added_devices_after_edit,
    _update_device_statuses,
)
from app.tasks.expiration import _activate_pending_reservation
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

Session = async_sessionmaker(engine, expire_on_commit=False)

TOKEN = "internal-token-1351"
INV = settings.inventory_service_url
CAB = settings.cabling_service_url
STATUS_URL = f"{INV}/devices/status/batch"
OWNER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", no_sleep)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


class Inventory:
    """Inventory's device table behind respx: the read batch, the per-device internal
    read, and the status batch, applied all or nothing.

    `mode` decides each status batch: "ok" applies it; "refuse" answers 503 and writes
    nothing; "unreachable" raises ConnectError and writes nothing; "lost" writes the
    whole batch and then raises ReadTimeout (the answer is lost after the commit).
    `modes`, when set, is consumed one entry per call before `mode` applies. `on_call`
    runs (awaited) before each status batch is judged.
    """

    def __init__(self, router, devices: dict[uuid.UUID, dict]):
        self.devices = devices
        self.mode = "ok"
        self.modes: list[str] = []
        self.on_call = None
        self.calls: list[tuple[list[str], str]] = []
        router.post(f"{INV}/devices/batch").mock(side_effect=self._read_batch)
        router.get(url__regex=rf"^{INV}/devices/[^/]+/internal$").mock(side_effect=self._read)
        self.route = router.post(STATUS_URL).mock(side_effect=self._status_batch)
        router.route(url__startswith=CAB).mock(return_value=httpx.Response(204))

    def status(self, device_id) -> str:
        return self.devices[device_id]["status"]

    def statuses(self) -> set[str]:
        return {d["status"] for d in self.devices.values()}

    def _read_batch(self, request):
        ids = json.loads(request.content)["device_ids"]
        items = [self.devices[uuid.UUID(i)] for i in ids if uuid.UUID(i) in self.devices]
        return httpx.Response(200, json={"items": items})

    def _read(self, request):
        device_id = uuid.UUID(request.url.path.split("/")[-2])
        if device_id not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        return httpx.Response(200, json=self.devices[device_id])

    async def _status_batch(self, request):
        body = json.loads(request.content)
        ids = [uuid.UUID(i) for i in body["device_ids"]]
        self.calls.append(([str(i) for i in ids], body["status"]))
        if self.on_call is not None:
            await self.on_call()
        mode = self.modes.pop(0) if self.modes else self.mode
        if mode == "refuse":
            return httpx.Response(503, json={"detail": "refused"})
        if mode == "unreachable":
            raise httpx.ConnectError("unreachable", request=request)
        missing = sorted(str(i) for i in ids if i not in self.devices)
        if missing:
            return httpx.Response(
                404, json={"detail": {"error": "devices_not_found", "device_ids": missing}}
            )
        for i in ids:
            self.devices[i]["status"] = body["status"]
        if mode == "lost":
            raise httpx.ReadTimeout("answer lost", request=request)
        return httpx.Response(
            200, json={"status": body["status"], "device_ids": sorted(map(str, set(ids)))}
        )


def _device(device_id: uuid.UUID, *, status="AVAILABLE", exclusive=True, topology="PHYSICAL"):
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": topology,
        "status": status,
        "exclusive": exclusive,
    }


@pytest.fixture
def network(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    with respx.mock(assert_all_called=False) as router:
        yield router


def _inventory(network, count: int, **device_kwargs) -> tuple[Inventory, list[uuid.UUID]]:
    ids = [uuid.uuid4() for _ in range(count)]
    return Inventory(network, {i: _device(i, **device_kwargs) for i in ids}), ids


async def _override_get_db():
    async with Session() as session:
        yield session


def _client() -> AsyncClient:
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="caller-jwt"
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _booking(ids) -> dict:
    return {
        "device_ids": [str(i) for i in ids],
        "purpose": "issue 1351",
        "start_time": NOW.isoformat(),
        "end_time": (NOW + timedelta(hours=2)).isoformat(),
    }


async def _rows() -> list[Reservation]:
    async with Session() as s:
        return list((await s.execute(select(Reservation))).scalars().all())


async def _insert(status: ReservationStatus, device_ids) -> uuid.UUID:
    async with Session() as s:
        res = Reservation(
            user_id=OWNER,
            owner_name="owner",
            device_ids=[str(d) for d in device_ids],
            topology_type=TopologyType.PHYSICAL,
            purpose="issue 1351",
            start_time=NOW - timedelta(hours=1),
            end_time=NOW + timedelta(hours=2),
            status=status,
        )
        s.add(res)
        await s.commit()
        return res.id


# --- one call per transition --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_twenty_device_booking_and_its_cancel_each_write_inventory_once(network):
    """The issue's acceptance: booking 20 devices makes ONE status call, holding all
    20, and the cancel makes one more, releasing all 20."""
    inv, ids = _inventory(network, 20)
    async with _client() as ac:
        created = await ac.post("/", json=_booking(ids))
        assert created.status_code == 201, created.text
        assert created.json()["status"] == "ACTIVE"
        assert inv.calls == [([str(i) for i in ids], "RESERVED")]
        assert inv.statuses() == {"RESERVED"}
        cancelled = await ac.delete(f"/{created.json()['id']}")
    assert cancelled.status_code == 204
    assert inv.route.call_count == 2
    sent, status = inv.calls[1]
    assert (sorted(sent), status) == (sorted(str(i) for i in ids), "AVAILABLE")
    assert inv.statuses() == {"AVAILABLE"}


@pytest.mark.asyncio
async def test_a_booking_that_mixes_physical_and_cloud_writes_no_status(network):
    """The batch opens no way around the uniformity rule: the refusal comes before any
    inventory write (RES-CREATE-10)."""
    inv, ids = _inventory(network, 2)
    inv.devices[ids[1]]["topology_type"] = "CLOUD"
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("All devices must share the same topology type")
    assert inv.route.call_count == 0
    assert await _rows() == []


# --- a failed flip leaves zero devices flipped -----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refuse", "unreachable", "lost"])
async def test_a_failed_flip_leaves_zero_devices_reserved(network, mode):
    """The issue's acceptance: three attempts that all fail land the row FAILED, answer
    503, and leave every device AVAILABLE. For a refusal and an unreachable inventory
    nothing was ever written; for an answer lost after inventory committed, every
    device WAS reserved, and the one release of the whole batch puts them back."""
    inv, ids = _inventory(network, 5)
    inv.modes = [mode, mode, mode]
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 503
    assert resp.json() == {"detail": INVENTORY_RESERVE_FAILED}
    (row,) = await _rows()
    assert row.status == ReservationStatus.FAILED
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3 + ["AVAILABLE"]
    assert all(sent == [str(i) for i in ids] for sent, _ in inv.calls)
    assert inv.statuses() == {"AVAILABLE"}


@pytest.mark.asyncio
async def test_a_device_gone_before_the_flip_fails_the_whole_batch(network):
    """A device inventory deleted between the create's read and its flip: the RESERVED
    batch is refused whole (a 404 on RESERVED is a failure, RES-HOLD-6), so no other
    device is reserved; the release drops the gone id and frees the rest."""
    inv, ids = _inventory(network, 3)
    gone = ids[1]

    async def delete_once():
        inv.devices.pop(gone, None)

    inv.on_call = delete_once
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 503
    assert inv.statuses() == {"AVAILABLE"}
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3 + ["AVAILABLE"] * 2
    assert inv.calls[-1] == ([str(ids[0]), str(ids[2])], "AVAILABLE")


@pytest.mark.asyncio
async def test_a_lost_answer_then_a_success_converges_on_every_device_reserved(network):
    """A retry after an unknown outcome is safe: the first attempt wrote and lost its
    answer, the second sends the same batch, and the booking activates."""
    inv, ids = _inventory(network, 4)
    inv.modes = ["lost"]
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 201
    assert resp.json()["status"] == "ACTIVE"
    assert inv.calls == [([str(i) for i in ids], "RESERVED")] * 2
    assert inv.statuses() == {"RESERVED"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "lost"])
async def test_a_create_that_loses_to_a_cancel_mid_flip_releases_every_device(network, mode):
    """A cancel commits while the create's batch is in flight (RES-CREATE-16). The
    cancel here is a bare status write, so it releases nothing itself: the devices end
    AVAILABLE only through the loser's release, which must carry the whole batch,
    whether the flip answered (ok, the compare-and-swap into ACTIVE loses) or lost
    every answer after writing (lost, the compare-and-swap into FAILED loses)."""
    inv, ids = _inventory(network, 3)

    async def cancel_once():
        inv.on_call = None
        async with Session() as s:
            (row,) = (await s.execute(select(Reservation))).scalars().all()
            row.status = ReservationStatus.CANCELLED
            await s.commit()

    inv.on_call = cancel_once
    inv.mode = mode
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    (row,) = await _rows()
    assert row.status == ReservationStatus.CANCELLED
    # The loser answers the row as the cancel left it, on both paths.
    assert resp.status_code == 201
    assert resp.json()["status"] == "CANCELLED"
    reserved_calls = 1 if mode == "ok" else 3
    assert [status for _, status in inv.calls] == ["RESERVED"] * reserved_calls + ["AVAILABLE"]
    assert inv.calls[-1] == ([str(i) for i in ids], "AVAILABLE")
    assert inv.statuses() == {"AVAILABLE"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refuse", "lost"])
async def test_a_scheduled_activation_whose_flip_fails_releases_every_device(network, mode):
    """The scheduled path's flip failure reverts the claim to PENDING, which holds
    nothing, and releases the whole batch: after an answer lost three times every
    device WAS reserved, and only that release frees them (RES-HOLD-11)."""
    inv, ids = _inventory(network, 3)
    rid = await _insert(ReservationStatus.PENDING_PROVISION, ids)
    inv.mode = mode
    assert await _activate_pending_reservation(rid) is False
    async with Session() as s:
        assert (await s.get(Reservation, rid)).status == ReservationStatus.PENDING
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3 + ["AVAILABLE"]
    assert sorted(inv.calls[-1][0]) == sorted(str(i) for i in ids)
    # In "lost" the release, too, writes and then loses its answer.
    assert inv.statuses() == {"AVAILABLE"}


# --- release: a device inventory no longer has counts as released (RES-HOLD-6) ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("gone_count", [1, 2, 3])
async def test_a_release_drops_the_gone_devices_and_frees_the_rest(network, caplog, gone_count):
    inv, ids = _inventory(network, 3, status="RESERVED")
    for did in ids[:gone_count]:
        del inv.devices[did]
    caplog.set_level(logging.INFO)
    await _update_device_statuses(ids, "AVAILABLE", raise_on_failure=True)
    left = [str(i) for i in ids[gone_count:]]
    expected = [([str(i) for i in ids], "AVAILABLE")] + ([(left, "AVAILABLE")] if left else [])
    assert inv.calls == expected
    assert inv.statuses() <= {"AVAILABLE"}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    gone_lines = [r for r in caplog.records if "already gone from inventory" in r.getMessage()]
    assert len(gone_lines) == gone_count


@pytest.mark.asyncio
async def test_a_reserve_of_a_gone_device_fails_after_one_call(network):
    inv, ids = _inventory(network, 2)
    del inv.devices[ids[0]]
    with pytest.raises(RuntimeError, match="inventory status update failed for 2 device"):
        await _update_device_statuses(ids, "RESERVED", raise_on_failure=True)
    assert inv.route.call_count == 1
    assert inv.statuses() == {"AVAILABLE"}


GONE_ANSWERS_NOT_USABLE = {
    "not-json": httpx.Response(404, content=b"<html>not found</html>"),
    "route-missing": httpx.Response(404, json={"detail": "Not Found"}),
    "other-error": httpx.Response(404, json={"detail": {"error": "nope", "device_ids": []}}),
    "empty-list": httpx.Response(
        404, json={"detail": {"error": "devices_not_found", "device_ids": []}}
    ),
    "not-a-uuid": httpx.Response(
        404, json={"detail": {"error": "devices_not_found", "device_ids": ["x"]}}
    ),
    "an-id-not-sent": httpx.Response(
        404,
        json={"detail": {"error": "devices_not_found", "device_ids": [str(uuid.uuid4())]}},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", GONE_ANSWERS_NOT_USABLE.values(), ids=GONE_ANSWERS_NOT_USABLE.keys()
)
async def test_a_404_that_is_not_the_routes_own_refusal_is_a_failure(network, answer):
    """Only the batch route's own 404, naming ids this call sent, drops devices; any
    other 404 (an older inventory without the route, an unreadable body) fails closed
    after one call, so the release is retried and logged like any other failure."""
    route = network.post(STATUS_URL).mock(return_value=answer)
    ids = [uuid.uuid4(), uuid.uuid4()]
    with pytest.raises(RuntimeError, match="inventory status update failed for 2 device"):
        await _update_device_statuses(ids, "AVAILABLE", raise_on_failure=True)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_without_a_token_no_status_write_is_attempted(network, monkeypatch):
    inv, ids = _inventory(network, 2)
    monkeypatch.setattr(settings, "internal_api_token", "")
    await _update_device_statuses(ids, "RESERVED", raise_on_failure=True)
    assert inv.route.call_count == 0


@pytest.mark.asyncio
async def test_duplicate_ids_are_sent_once(network):
    inv, ids = _inventory(network, 2)
    await _update_device_statuses([ids[0], ids[1], ids[0]], "RESERVED", raise_on_failure=True)
    assert inv.calls == [([str(ids[0]), str(ids[1])], "RESERVED")]


# --- PATCH: a row that left ACTIVE during the hold gets the whole set back -------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "lost"])
async def test_a_hold_the_row_no_longer_holds_is_released_whole(network, mode):
    """The added devices' hold raced a cancel that committed during it. Whether the
    batch answered (ok) or wrote and lost every answer (lost, three attempts), the
    row no longer holds devices, so every added device goes back to AVAILABLE."""
    inv, ids = _inventory(network, 3)
    rid = await _insert(ReservationStatus.ACTIVE, ids)
    inv.mode = mode

    async def cancel_once():
        inv.on_call = None
        async with Session() as s:
            row = await s.get(Reservation, rid)
            row.status = ReservationStatus.CANCELLED
            await s.commit()

    inv.on_call = cancel_once
    async with Session() as s:
        await _hold_added_devices_after_edit(s, rid, ids, OWNER)
    reserved_calls = 1 if mode == "ok" else 3
    assert [status for _, status in inv.calls] == ["RESERVED"] * reserved_calls + ["AVAILABLE"]
    assert inv.statuses() == {"AVAILABLE"}


@pytest.mark.asyncio
async def test_a_failed_hold_on_a_row_still_active_releases_nothing(network):
    """The edit stands by decision (RES-PATCH-10): a refused hold on a row that is
    still ACTIVE is logged and no release follows."""
    inv, ids = _inventory(network, 2)
    rid = await _insert(ReservationStatus.ACTIVE, ids)
    inv.mode = "refuse"
    async with Session() as s:
        await _hold_added_devices_after_edit(s, rid, ids, OWNER)
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3
    assert inv.statuses() == {"AVAILABLE"}


# --- a release that fails is logged with the path's own action (RES-HOLD-11) -----------


def _cancel_on_first_call(inv: Inventory, rid_lookup):
    async def cancel_once():
        inv.on_call = None
        async with Session() as s:
            row = await s.get(Reservation, await rid_lookup())
            row.status = ReservationStatus.CANCELLED
            await s.commit()

    return cancel_once


async def _only_row_id():
    (row,) = await _rows()
    return row.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["create-flip-failure", "create-lost-to-cancel", "patch-hold-on-cancelled-row"],
)
async def test_a_failed_release_is_logged_with_the_paths_action(network, caplog, path):
    """Inventory refuses every batch, the release included: the release is attempted
    once, nothing is raised to the caller beyond what the path itself answers, and
    one ERROR line names the path's action and the reservation."""
    inv, ids = _inventory(network, 2)
    inv.mode = "refuse"
    caplog.set_level(logging.INFO)
    if path == "patch-hold-on-cancelled-row":
        rid = await _insert(ReservationStatus.ACTIVE, ids)

        async def this_row():
            return rid

        inv.on_call = _cancel_on_first_call(inv, this_row)
        async with Session() as s:
            await _hold_added_devices_after_edit(s, rid, ids, OWNER)
        action = "reservation_update_hold_revert_failed"
    else:
        if path == "create-lost-to-cancel":
            inv.on_call = _cancel_on_first_call(inv, _only_row_id)
        async with _client() as ac:
            resp = await ac.post("/", json=_booking(ids))
        rid = await _only_row_id()
        if path == "create-flip-failure":
            assert resp.status_code == 503
            action = "reservation_provision_revert_failed"
        else:
            assert resp.status_code == 201
            action = "reservation_lost_activation_revert_failed"
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3 + ["AVAILABLE"]
    (line,) = [r for r in caplog.records if r.__dict__.get("action") == action]
    assert line.levelno == logging.ERROR
    assert line.reservation_id == str(rid)
    assert sorted(line.device_ids) == sorted(str(i) for i in ids)
