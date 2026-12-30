"""Reservations writes device holds with one all-or-nothing inventory batch (issue #1351,
RES-HOLD-6, RES-HOLD-10, RES-HOLD-11, RES-HOLD-14, RES-CREATE-15).

Nothing between the route (or the service function) and the network is patched:
respx answers under httpx with `Inventory`, a fake of inventory's device table that
applies `POST /devices/status/batch` the way the real route does (every listed device
or none, 404 naming every unknown id) and can be told to refuse with a 4xx or a 5xx,
to fail before connecting, or to write and then lose the answer (the unknown outcome:
a timeout after inventory committed). Each test asserts the fake's table, so "zero
devices flipped" is a fact about the devices, not about which calls were made.

A path that tried to reserve and then holds nothing leaves its devices free, whatever
became of its attempts (RES-HOLD-11): one that ended its hold itself releases them, and one
that lost its row to a cancel writes nothing after it, since the cancel's write is the newer
one (RES-HOLD-14).
"""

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
from app.models.owed_release import OwedRelease
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.services.reservation_service import (
    INVENTORY_RESERVE_FAILED,
    _hold_added_devices_after_edit,
    _update_device_statuses,
    cancel_reservation,
)
from app.tasks.expiration import _activate_pending_reservation
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._inventory_stand_in import STATUS_URL, Inventory
from tests._inventory_stand_in import device_record as _device

Session = async_sessionmaker(engine, expire_on_commit=False)

TOKEN = "internal-token-1351"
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


def _client(user: uuid.UUID = OWNER) -> AsyncClient:
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(user),
        "username": "owner" if user == OWNER else "other",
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
@pytest.mark.parametrize("mode", ["refuse", "lost", "reject", "unreachable"])
async def test_a_failed_flip_leaves_zero_devices_reserved(network, mode):
    """The issue's acceptance: three attempts that all fail land the row FAILED, answer
    503, and leave every device AVAILABLE. For an answer lost after inventory
    committed every device WAS reserved, and the one release of the whole batch puts
    them back; after any other failure it changes nothing (RES-HOLD-11)."""
    inv, ids = _inventory(network, 5)
    inv.modes = [mode, mode, mode]
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 503
    assert resp.json() == {"detail": INVENTORY_RESERVE_FAILED}
    (row,) = await _rows()
    assert row.status == ReservationStatus.FAILED
    sent = [str(i) for i in ids]
    assert inv.calls == [(sent, "RESERVED")] * 3 + [(sent, "AVAILABLE")]
    assert inv.statuses() == {"AVAILABLE"}


@pytest.mark.asyncio
async def test_a_device_gone_before_the_flip_fails_the_whole_batch(network):
    """A device inventory deleted between the create's read and its flip: the RESERVED
    batch is refused whole with a 404 (a failure on RESERVED, RES-HOLD-6), so no device
    is reserved, and the release leaves the gone one out."""
    inv, ids = _inventory(network, 3)
    gone = ids[1]

    async def delete_once():
        inv.devices.pop(gone, None)

    inv.on_call = delete_once
    async with _client() as ac:
        resp = await ac.post("/", json=_booking(ids))
    assert resp.status_code == 503
    assert inv.statuses() == {"AVAILABLE"}
    kept = [str(i) for i in ids if i != gone]
    assert inv.calls == [([str(i) for i in ids], "RESERVED")] * 3 + [(kept, "AVAILABLE")]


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
@pytest.mark.parametrize("mode", ["refuse", "lost", "reject"])
async def test_a_scheduled_activation_whose_flip_fails_releases_every_device(network, mode):
    """The scheduled path's flip failure reverts the claim to PENDING, which holds
    nothing, and releases the whole batch: after an answer lost three times every
    device WAS reserved, and only that release frees them. It releases after a 4xx
    too: a same-tick predecessor's release left these devices alone because this row
    held them (RES-HOLD-11)."""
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


# --- a path that holds nothing leaves its devices free (RES-HOLD-11, RES-HOLD-14) ---------

OTHER = uuid.uuid4()

# The fake's answers to the attempts of the write, one for each: refused with a 4xx or never
# sent, nothing written; answered 5xx, the caller cannot know; written, the answer lost.
ATTEMPTS = {
    "4xx-4xx-4xx": ["reject"] * 3,
    "connect-error-x3": ["unreachable"] * 3,
    "connect-timeout-x3": ["connect-timeout"] * 3,
    "connect-error-4xx-connect-timeout": ["unreachable", "reject", "connect-timeout"],
    "timeout-then-4xx": ["lost", "reject", "reject"],
    "4xx-then-timeout": ["reject", "reject", "lost"],
    "4xx-timeout-4xx": ["reject", "lost", "reject"],
    "5xx-x3": ["refuse"] * 3,
    "5xx-then-4xx": ["refuse", "reject", "reject"],
    "taken": ["ok"],
}

# create: the flip fails and the row lands FAILED. The others lose their row to a cancel
# that commits, and has its own release answered, while the write's first call is on its
# way: a create, an edit that added the devices, and the sweep's activation of a claimed row.
PATHS = ["create", "create-lost-to-cancel", "patch-on-cancelled-row", "scheduled"]


async def _cancel(inv: Inventory, rid: uuid.UUID) -> None:
    """The real cancel, all of whose calls inventory answers."""
    modes, inv.modes = inv.modes, []
    async with Session() as s:
        cancelled = await cancel_reservation(s, rid, OWNER, "t")
    assert cancelled.status == ReservationStatus.CANCELLED
    inv.modes = modes


async def _only_row_id():
    (row,) = await _rows()
    return row.id


async def _drive(path: str, inv: Inventory, ids, modes, *, during=None):
    """Run `path` with `ids`; its write's attempts are answered by `modes` (setup calls,
    such as the booking a PATCH edits, by "ok"). During the write's first call the row is
    cancelled (all but "create"), then `during` is awaited. Returns the devices the write
    targets and the calls from the write's first one on."""
    rid = None
    target = list(ids)
    if path == "patch-on-cancelled-row":
        async with _client() as ac:
            created = await ac.post("/", json=_booking(ids[:1]))
        assert created.json()["status"] == "ACTIVE", created.text
        rid = uuid.UUID(created.json()["id"])
        target = list(ids[1:])
    elif path == "scheduled":
        rid = await _insert(ReservationStatus.PENDING_PROVISION, ids)
    start = len(inv.calls)
    inv.modes = list(modes)

    async def first_call():
        inv.on_call = None
        if path != "create":
            await _cancel(inv, rid or await _only_row_id())
        if during is not None:
            await during()

    inv.on_call = first_call
    if path in ("create", "create-lost-to-cancel"):
        async with _client() as ac:
            resp = await ac.post("/", json=_booking(ids))
        assert resp.status_code == (503 if path == "create" else 201), resp.text
        # The loser answers the row as the cancel left it.
        assert path == "create" or resp.json()["status"] == "CANCELLED"
    elif path == "patch-on-cancelled-row":
        async with _client() as ac:
            resp = await ac.patch(f"/{rid}", json={"device_ids": [str(i) for i in ids]})
        assert resp.status_code == 200, resp.text
    else:
        assert await _activate_pending_reservation(rid) is False
    return target, inv.calls[start:]


async def _owed() -> list:
    async with Session() as s:
        return list((await s.execute(select(OwedRelease.device_id))).scalars())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "modes"),
    [
        pytest.param(path, modes, id=f"{path}:{name}")
        for path in PATHS
        for name, modes in ATTEMPTS.items()
        # A create with nothing in its way activates.
        if (path, name) != ("create", "taken")
    ],
)
async def test_a_path_that_holds_nothing_leaves_its_devices_free(network, path, modes):
    """Every device ends AVAILABLE with nothing owed, whatever became of each attempt. After
    the cancel nothing asks for RESERVED again: who has the devices is read anew for each
    attempt."""
    inv, ids = _inventory(network, 3)
    target, calls = await _drive(path, inv, ids, modes)
    assert {inv.status(i) for i in target} == {"AVAILABLE"}
    assert await _owed() == []
    asked = [status for _, status in calls]
    if path == "create":
        assert asked == ["RESERVED"] * len(modes) + ["AVAILABLE"]
    else:
        assert (asked[0], set(asked[1:])) == ("RESERVED", {"AVAILABLE"})
    assert all(set(c) <= {str(i) for i in ids} for c, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["MAINTENANCE", "OFFLINE"])
@pytest.mark.parametrize("modes", ATTEMPTS.values(), ids=ATTEMPTS.keys())
@pytest.mark.parametrize("path", PATHS)
async def test_a_status_an_admin_sets_while_the_write_is_on_its_way_stands(
    network, path, modes, status
):
    """The path reads the devices AVAILABLE; an admin takes one out of use before the write
    arrives. Neither the write nor the release that follows changes it (RES-HOLD-14)."""
    if (path, modes) == ("create", ["ok"]):
        modes = ["reject"] * 3
    inv, ids = _inventory(network, 3)

    async def admin_sets_it():
        inv.devices[ids[-1]]["status"] = status

    await _drive(path, inv, ids, modes, during=admin_sets_it)
    assert inv.status(ids[-1]) == status
    assert {inv.status(i) for i in ids[:-1]} == {"AVAILABLE"}


@pytest.mark.asyncio
@pytest.mark.parametrize("modes", ATTEMPTS.values(), ids=ATTEMPTS.keys())
@pytest.mark.parametrize("path", ["create-lost-to-cancel", "patch-on-cancelled-row"])
async def test_a_lost_write_never_frees_a_device_another_booking_then_holds(network, path, modes):
    """User A's cancel frees device D while A's own write is still on its way, and user B
    books D before that arrives. D stays RESERVED for B through everything A still sends."""
    inv, ids = _inventory(network, 2)
    device = ids[-1]

    async def b_books():
        modes_of_a, inv.modes = inv.modes, []
        async with _client(OTHER) as bc:
            resp = await bc.post("/", json=_booking([device]))
        assert resp.status_code == 201, resp.text
        inv.modes = modes_of_a

    await _drive(path, inv, ids, modes, during=b_books)
    rows = {r.user_id: r.status for r in await _rows()}
    assert rows[OTHER] == ReservationStatus.ACTIVE
    assert inv.status(device) == "RESERVED"


# --- release: a device inventory no longer has counts as released (RES-HOLD-6) ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("gone_count", [1, 2, 3])
async def test_a_release_drops_the_gone_devices_and_frees_the_rest(network, caplog, gone_count):
    inv, ids = _inventory(network, 3, status="RESERVED")
    for did in ids[:gone_count]:
        del inv.devices[did]
    caplog.set_level(logging.INFO)
    await _update_device_statuses(ids, "AVAILABLE", 1)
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
        await _update_device_statuses(ids, "RESERVED", 1)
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
        await _update_device_statuses(ids, "AVAILABLE", 1)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_a_404_with_another_error_code_fails_closed_even_naming_sent_ids(network):
    """Only the route's own `devices_not_found` refusal drops ids: a 404 whose detail
    names ids this call sent under any other error code is a failure after one call."""
    ids = [uuid.uuid4(), uuid.uuid4()]
    route = network.post(STATUS_URL).mock(
        return_value=httpx.Response(
            404, json={"detail": {"error": "not_the_route", "device_ids": [str(ids[0])]}}
        )
    )
    with pytest.raises(RuntimeError, match="inventory status update failed for 2 device"):
        await _update_device_statuses(ids, "AVAILABLE", 1)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_without_a_token_no_status_write_is_attempted(network, monkeypatch):
    inv, ids = _inventory(network, 2)
    monkeypatch.setattr(settings, "internal_api_token", "")
    await _update_device_statuses(ids, "RESERVED", 1)
    assert inv.route.call_count == 0


@pytest.mark.asyncio
async def test_duplicate_ids_are_sent_once(network):
    inv, ids = _inventory(network, 2)
    await _update_device_statuses([ids[0], ids[1], ids[0]], "RESERVED", 1)
    assert inv.calls == [([str(ids[0]), str(ids[1])], "RESERVED")]


# --- PATCH: a hold inventory does not take ----------------------------------------------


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


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["create", "scheduled"])
async def test_a_failed_release_is_logged_with_the_paths_action(network, caplog, path):
    """Inventory refuses every batch, the release included: the release is attempted
    once, nothing is raised to the caller beyond what the path itself answers, and
    one ERROR line names the path's action and the reservation."""
    inv, ids = _inventory(network, 2)
    inv.mode = "refuse"
    caplog.set_level(logging.INFO)
    if path == "create":
        action = "reservation_provision_revert_failed"
        async with _client() as ac:
            assert (await ac.post("/", json=_booking(ids))).status_code == 503
        rid = await _only_row_id()
    else:
        action = "reservation_activation_revert_failed"
        rid = await _insert(ReservationStatus.PENDING_PROVISION, ids)
        assert await _activate_pending_reservation(rid) is False
    assert [status for _, status in inv.calls] == ["RESERVED"] * 3 + ["AVAILABLE"]
    (line,) = [r for r in caplog.records if r.__dict__.get("action") == action]
    assert line.levelno == logging.ERROR
    assert line.reservation_id == str(rid)
    assert sorted(line.device_ids) == sorted(str(i) for i in ids)
    assert sorted(await _owed()) == sorted(ids)
