"""A device's status in inventory has one writer in reservations, which writes what is true
when it writes, and which the sweep repeats until inventory has confirmed it, for a hold that
begins as for one that ends (issues #2532 and #2533, RES-HOLD-13 to RES-HOLD-15).

Two tables, over the fake device table of `tests/_inventory_stand_in.py`:

- a second actor (a cancel, a booking, a later edit, an admin, a sweep) between any two steps
  of a write: after the holders are read and before the number is drawn, after the commit and
  before the call, while the call is on its way, and after it;
- each request the owner sends (the read of a device, the read of the held devices, a status
  write in either direction) lost, late, or answered in the wrong shape.

After each, one run of the sweep with inventory well: a device is RESERVED exactly while a
reservation in PENDING_PROVISION or ACTIVE has it, unless an admin has set it MAINTENANCE or
OFFLINE, which stands. test_owed_release.py has every way a hold ends, and
test_owed_release_live_pg.py the same races on PostgreSQL.
"""

import contextlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import herd_common.retry as retry_module
import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine
from app.models.owed_release import OwedRelease
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.models.status_write_counter import StatusWriteCounter
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import owed_release, status_number
from app.services import reservation_service as svc
from app.tasks import expiration
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._inventory_stand_in import Inventory, device_record

Session = async_sessionmaker(engine, expire_on_commit=False)

OWNER = uuid.uuid4()
PENDING = ReservationStatus.PENDING
PROVISION = ReservationStatus.PENDING_PROVISION
ACTIVE = ReservationStatus.ACTIVE
HOUR = timedelta(hours=1)
sweep = expiration._run_owed_release_reconcile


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


@pytest.fixture
def inv(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "internal-token-2533")
    with respx.mock(assert_all_called=False) as router:
        yield Inventory(router, {})


def _add_device(inv, status="AVAILABLE", **kwargs) -> uuid.UUID:
    device_id = uuid.uuid4()
    inv.devices[device_id] = device_record(device_id, status=status, **kwargs)
    return device_id


async def _insert(status, *device_ids, start=None) -> uuid.UUID:
    async with Session() as s:
        row = Reservation(
            id=uuid.uuid4(),
            user_id=OWNER,
            device_ids=list(device_ids),
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start or NOW - HOUR,
            end_time=NOW + HOUR,
            status=status,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _owed() -> list[uuid.UUID]:
    async with Session() as s:
        return list((await s.execute(select(OwedRelease.device_id))).scalars())


async def _held() -> set[uuid.UUID]:
    async with Session() as s:
        rows = (await s.execute(select(Reservation))).scalars()
        return {d for r in rows if r.status in (PROVISION, ACTIVE) for d in r.device_ids}


def _actions(caplog, action):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


# --- what reservations does to a device ----------------------------------------------------


async def _create(*device_ids):
    body = ReservationCreate(
        device_ids=list(device_ids), purpose="t", start_time=NOW, end_time=NOW + HOUR
    )
    async with Session() as s:
        return await svc.create_reservation(s, body, OWNER, "t")


async def _cancel(rid):
    async with Session() as s:
        return await svc.cancel_reservation(s, rid, OWNER, "t")


async def _edit(rid, *device_ids):
    async with Session() as s:
        body = ReservationUpdate(device_ids=list(device_ids))
        return await svc.update_reservation(s, rid, OWNER, body, token="t")


async def _cancel_every_holder(inv, device):
    """And a process that ends one in its own way: whoever has the device by now."""
    async with Session() as s:
        rows = (await s.execute(select(Reservation))).scalars().all()
    for row in rows:
        if row.status in (PROVISION, ACTIVE) and device in row.device_ids:
            await _cancel(row.id)


# Each returns a call that begins or ends a hold on the device and sends one status write.


async def _a_create(inv, device):
    return lambda: _create(device)


async def _an_edit_that_adds_it(inv, device):
    rid = await _insert(ACTIVE)
    kept = _add_device(inv, status="RESERVED")
    async with Session() as s:
        row = await s.get(Reservation, rid)
        row.add_devices([kept], {})
        await s.commit()
    return lambda: _edit(rid, kept, device)


async def _a_scheduled_start(inv, device):
    await _insert(PENDING, device)
    return expiration._run_expiration_cycle


async def _a_cancel(inv, device):
    inv.devices[device]["status"] = "RESERVED"
    rid = await _insert(ACTIVE, device)
    return lambda: _cancel(rid)


async def _an_edit_that_takes_it_off(inv, device):
    kept = _add_device(inv, status="RESERVED")
    inv.devices[device]["status"] = "RESERVED"
    rid = await _insert(ACTIVE, kept, device)
    return lambda: _edit(rid, kept)


async def _a_sweep_that_releases_it(inv, device):
    inv.devices[device]["status"] = "RESERVED"
    async with Session() as s:
        await owed_release.owe(s, uuid.uuid4(), [device])
        await s.commit()
    return sweep


async def _a_sweep_that_finds_it_available(inv, device):
    await _insert(ACTIVE, device)
    return sweep


FIRST = [
    _a_create,
    _an_edit_that_adds_it,
    _a_scheduled_start,
    _a_cancel,
    _an_edit_that_takes_it_off,
    _a_sweep_that_releases_it,
    _a_sweep_that_finds_it_available,
]
first = pytest.mark.parametrize("first", FIRST, ids=lambda f: f.__name__.strip("_"))


# What another does to the same device meanwhile.


async def _it_is_cancelled(inv, device):
    await _cancel_every_holder(inv, device)


async def _it_is_booked(inv, device):
    if device not in await _held() and inv.status(device) == "AVAILABLE":
        with contextlib.suppress(svc.WindowConflict):  # one put back to PENDING books it
            await _create(device)


async def _it_is_claimed_for_a_scheduled_start(inv, device):
    if device not in await _held():
        await _insert(PENDING, device)
        await expiration._run_expiration_cycle()


async def _it_is_booked_and_cancelled(inv, device):
    await _it_is_booked(inv, device)
    await _cancel_every_holder(inv, device)


async def _its_holder_ends_and_the_process_stops(inv, device):
    async with Session() as s:
        for row in (await s.execute(select(Reservation))).scalars().all():
            if device in row.device_ids:
                await svc._claim_status_transition(
                    s, row.id, (PROVISION, ACTIVE), ReservationStatus.CANCELLED, ended_at=NOW
                )
        await s.commit()


async def _the_sweep_runs(inv, device):
    await sweep()


async def _an_admin_takes_it_out_of_use(inv, device):
    inv.devices[device]["status"] = "MAINTENANCE"


async def _an_admin_sets_it_available(inv, device):
    inv.devices[device]["status"] = "AVAILABLE"


SECOND = [
    _it_is_cancelled,
    _it_is_booked,
    _it_is_claimed_for_a_scheduled_start,
    _it_is_booked_and_cancelled,
    _its_holder_ends_and_the_process_stops,
    _the_sweep_runs,
    _an_admin_takes_it_out_of_use,
    _an_admin_sets_it_available,
]
second = pytest.mark.parametrize("second", SECOND, ids=lambda f: f.__name__.strip("_"))


def _between_steps(monkeypatch, inv, place, act):
    """Run `act` once at `place` of the next status write."""
    left = [act]

    async def once():
        if left:
            inv.on_call = None
            await left.pop()()

    if place == "while the call is on its way":
        inv.on_call = once
        return
    name, module = {
        "before the number": ("draw", status_number),
        "after the commit and before the call": ("_update_device_statuses", svc),
        "after the call": ("_update_device_statuses", svc),
    }[place]
    real = getattr(module, name)

    async def wrapped(*args, **kwargs):
        if place != "after the call":
            await once()
        answer = await real(*args, **kwargs)
        if place == "after the call":
            await once()
        return answer

    monkeypatch.setattr(module, name, wrapped)


PLACES = [
    "before the number",
    "after the commit and before the call",
    "while the call is on its way",
    "after the call",
]


async def _assert_true_status(inv, device, admin=False):
    held = device in await _held()
    want = "MAINTENANCE" if admin else "RESERVED" if held else "AVAILABLE"
    assert (inv.status(device), held) == (want, held)
    assert await _owed() == []


@first
@second
@pytest.mark.parametrize("place", PLACES)
async def test_a_second_actor_between_two_steps_of_a_write(inv, monkeypatch, first, second, place):
    """One run of the sweep later the status is the true one, an admin's MAINTENANCE stands,
    and whoever asked has an answer."""
    device = _add_device(inv)
    call = await first(inv, device)
    _between_steps(monkeypatch, inv, place, lambda: second(inv, device))
    await call()
    await sweep()
    await _assert_true_status(inv, device, admin=second is _an_admin_takes_it_out_of_use)
    # And the next tick finds nothing to do.
    calls = len(inv.calls)
    await sweep()
    assert len(inv.calls) == calls


@first
@second
async def test_a_write_applied_after_a_newer_one_changes_nothing(inv, first, second):
    """The first's own calls get no answer and are applied at the very end, after the second
    actor and the sweep, in every order among themselves."""
    device = _add_device(inv)
    call = await first(inv, device)
    late, answers = [], [True]

    async def no_answer(request):
        if answers:
            late.append(json.loads(request.content))
            raise httpx.ReadTimeout("no answer in time", request=request)
        return await inv._status_batch(request)

    inv.route.mock(side_effect=no_answer)
    with contextlib.suppress(RuntimeError):  # a create whose three writes went unanswered
        await call()
    answers.clear()
    assert late
    await second(inv, device)
    await sweep()
    admin = second is _an_admin_takes_it_out_of_use
    await _assert_true_status(inv, device, admin=admin)
    for body in [*late, *reversed(late)]:
        ids = [uuid.UUID(i) for i in body["device_ids"]]
        inv.apply(ids, body["status"], body["only_from"], body["write_number"])
        await _assert_true_status(inv, device, admin=admin)


# --- each request lost, late, or answered in the wrong shape ---------------------------------


def _json(status, body):
    return lambda request: httpx.Response(status, json=body)


def _raises(error):
    def raise_it(request):
        raise error("t", request=request)

    return raise_it


FAILURES = {
    "no connection": _raises(httpx.ConnectError),
    "no answer": _raises(httpx.ReadTimeout),
    "the connection is lost": _raises(httpx.RemoteProtocolError),
    "500": _json(500, {"detail": "Internal Server Error"}),
    "403": _json(403, {"detail": "Invalid internal token"}),
    "422": _json(422, {"detail": []}),
}
WRONG_SHAPES = {
    "an empty body": lambda request: httpx.Response(200),
    "no JSON": lambda request: httpx.Response(200, content=b"<html>"),
    "null": _json(200, None),
    "a list where an object belongs": _json(200, []),
    "an object where a list belongs": _json(200, {}),
    "entries of another kind": _json(200, ["x", 7]),
    "an entry with no id": _json(200, [{"status": "AVAILABLE"}]),
}
ANSWERS = FAILURES | WRONG_SHAPES
any_answer = pytest.mark.parametrize("answer", ANSWERS.values(), ids=ANSWERS.keys())


@first
@any_answer
@pytest.mark.parametrize("applied", [False, True])
async def test_a_status_write_whose_answer_is_lost_or_wrong(inv, first, answer, applied):
    """Applied or not, and whatever the answer says of it, the next run of the sweep ends with
    the true status."""
    device = _add_device(inv)
    call = await first(inv, device)

    async def answered_so(request):
        if applied:
            body = json.loads(request.content)
            ids = [uuid.UUID(i) for i in body["device_ids"]]
            inv.apply(ids, body["status"], body["only_from"], body["write_number"])
        return answer(request)

    inv.route.mock(side_effect=answered_so)
    with contextlib.suppress(RuntimeError):  # a create that got three such answers
        await call()
    inv.route.mock(side_effect=inv._status_batch)
    await sweep()
    await _assert_true_status(inv, device)


WRONG_NUMBERS = [
    {"write_number": None},
    {"write_number": 10**9},
    {"write_number": "1"},
    {"newer_number": "9"},
    {"newer_number": True},
]


@pytest.mark.parametrize("changed", WRONG_NUMBERS, ids=str)
async def test_a_release_is_settled_only_by_an_answer_that_names_its_number(inv, caplog, changed):
    device = _add_device(inv, status="RESERVED")
    rid = await _insert(ACTIVE, device)

    async def says_so(request):
        answer = await inv._status_batch(request)
        return httpx.Response(200, json=answer.json() | changed)

    inv.route.mock(side_effect=says_so)
    with caplog.at_level(logging.WARNING):
        await _cancel(rid)
    assert (inv.status(device), await _owed()) == ("AVAILABLE", [device])
    assert _actions(caplog, "device_status_write_unconfirmed")
    inv.route.mock(side_effect=inv._status_batch)
    await sweep()
    await _assert_true_status(inv, device)


@any_answer
async def test_a_device_whose_read_is_lost_or_wrong_stays_owed(inv, answer):
    device = _add_device(inv, status="RESERVED")
    rid = await _insert(ACTIVE, device)
    inv.read_answer = answer
    await _cancel(rid)
    # An object without `exclusive` is read as exclusive, as every reader does.
    readable = answer is WRONG_SHAPES["an object where a list belongs"]
    assert len(inv.calls) == int(readable)
    assert await _owed() == ([] if readable else [device])
    inv.read_answer = None
    await sweep()
    await _assert_true_status(inv, device)


@any_answer
async def test_a_read_of_the_held_devices_that_is_lost_or_wrong(inv, caplog, answer):
    """Nothing is stored for that tick, and the next one finds the device. The releases of
    the same tick go on when inventory answered at all."""
    device, owed = _add_device(inv), _add_device(inv, status="RESERVED")
    await _insert(ACTIVE, device)
    async with Session() as s:
        await owed_release.owe(s, uuid.uuid4(), [owed])
        await s.commit()
    inv.held_read_answer = answer
    with caplog.at_level(logging.WARNING):
        await sweep()
    lines = _actions(caplog, "held_devices_read_failed")
    if answer is WRONG_SHAPES["a list where an object belongs"]:
        assert lines == []  # here an honest answer: inventory has none of them
    else:
        assert ["1 held device(s)" in line.getMessage() for line in lines] == [True]
    unanswered = {"no connection", "no answer", "the connection is lost"}
    answered = answer not in [FAILURES[name] for name in unanswered]
    assert inv.status(device) == "AVAILABLE"
    assert inv.status(owed) == ("AVAILABLE" if answered else "RESERVED")
    inv.held_read_answer = None
    await sweep()
    assert (inv.status(device), inv.status(owed)) == ("RESERVED", "AVAILABLE")
    assert await _owed() == []


# --- the sweep looks at every held device (issue #2532, RES-HOLD-15) -------------------------


async def test_an_added_device_is_reserved_a_tick_after_its_three_tries_were_refused(inv, caplog):
    device, kept = _add_device(inv), _add_device(inv, status="RESERVED")
    rid = await _insert(ACTIVE, kept)
    inv.modes = ["refuse"] * 3
    with caplog.at_level(logging.WARNING):
        await _edit(rid, kept, device)
        assert (inv.status(device), await _owed()) == ("AVAILABLE", [])
        await sweep()
    await _assert_true_status(inv, device)
    [line] = _actions(caplog, "held_device_shown_available")
    assert (line.reservation_id, line.device_id) == (str(rid), str(device))
    assert len(_actions(caplog, "reservation_update_hold_failed")) == 1


@pytest.mark.parametrize("holding", [PROVISION, ACTIVE])
async def test_a_process_that_stops_between_a_hold_and_its_write(inv, holding):
    device = _add_device(inv)
    await _insert(holding, device)
    await sweep()
    await _assert_true_status(inv, device)
    assert inv.conditions == ["AVAILABLE"]


@pytest.mark.parametrize("holding", list(ReservationStatus))
@pytest.mark.parametrize("status", ["AVAILABLE", "RESERVED", "MAINTENANCE", "OFFLINE"])
@pytest.mark.parametrize("exclusive", [True, False])
async def test_only_an_exclusive_held_device_shown_available_is_written(
    inv, holding, status, exclusive, caplog
):
    """Nor is any other found, which would log it and read it again on every tick."""
    device = _add_device(inv, status=status, exclusive=exclusive)
    await _insert(holding, device)
    with caplog.at_level(logging.WARNING):
        await sweep()
    wrong = holding in (PROVISION, ACTIVE) and status == "AVAILABLE" and exclusive
    assert inv.calls == ([([str(device)], "RESERVED")] if wrong else [])
    assert inv.status(device) == ("RESERVED" if wrong else status)
    assert len(_actions(caplog, "held_device_shown_available")) == int(wrong)
    assert await _owed() == []


async def test_a_device_whose_maintenance_ends_during_the_hold_is_reserved_within_a_tick(inv):
    """The hold began while the device was out of use, and left it so."""
    device = _add_device(inv, status="MAINTENANCE")
    rid = await _insert(PENDING, device)
    await expiration._run_expiration_cycle()
    async with Session() as s:
        assert (await s.get(Reservation, rid)).status == ACTIVE
    await sweep()
    assert inv.status(device) == "MAINTENANCE"
    inv.devices[device]["status"] = "AVAILABLE"
    await sweep()
    await _assert_true_status(inv, device)


@pytest.mark.parametrize("status", ["MAINTENANCE", "OFFLINE"])
async def test_a_scheduled_start_keeps_the_status_an_admin_has_set_and_so_does_its_end(
    inv, status, caplog
):
    device, other = _add_device(inv, status=status), _add_device(inv)
    rid = await _insert(PENDING, device, other)
    with caplog.at_level(logging.WARNING):
        await expiration._run_expiration_cycle()
    assert (inv.status(device), inv.status(other)) == (status, "RESERVED")
    [line] = _actions(caplog, "hold_leaves_admin_status")
    assert line.device_ids == [str(device)]
    await _cancel(rid)
    assert (inv.status(device), inv.status(other)) == (status, "AVAILABLE")
    assert await _owed() == []
    # The release leaves the device out as well, and no reservation has it any more.
    assert _actions(caplog, "hold_leaves_admin_status") == [line]


async def test_the_held_devices_are_read_in_calls_of_500_and_nothing_else_is_asked(inv):
    devices = [_add_device(inv, status="RESERVED") for _ in range(1001)]
    wrong = sorted(devices)[-1]
    inv.devices[wrong]["status"] = "AVAILABLE"
    for start in range(0, 1001, 200):
        await _insert(ACTIVE, *devices[start : start + 200])
    await sweep()
    assert [len(ids) for ids in inv.held_reads] == [500, 500, 1]
    assert sorted(sum(inv.held_reads, [])) == sorted(map(str, devices))
    assert inv.calls == [([str(wrong)], "RESERVED")]


async def test_no_transaction_is_open_while_inventory_reads_the_held_devices(inv):
    """A slow inventory would keep a pooled connection for as long as it takes."""
    await _insert(ACTIVE, _add_device(inv, status="RESERVED"))
    during = []
    async with Session() as s:

        def note(request):
            during.append(s.in_transaction())
            return httpx.Response(200, json=[])

        inv.held_read_answer = note
        await svc.owe_held_devices_shown_available(s)
    assert during == [False]


async def test_a_scheduled_start_and_an_edit_write_nothing_to_a_shared_device(inv):
    """RES-HOLD-2, for the two paths that begin a hold beside a create."""
    kept, shared, later = (_add_device(inv, exclusive=e) for e in (True, False, False))
    rid = await _insert(PENDING, kept, shared)
    await expiration._run_expiration_cycle()
    await _edit(rid, kept, shared, later)
    assert {i for ids, _ in inv.calls for i in ids} == {str(kept)}
    assert [inv.status(d) for d in (kept, shared, later)] == ["RESERVED", "AVAILABLE", "AVAILABLE"]


async def test_beside_an_earlier_inventory_every_held_device_is_put_right_in_one_tick(inv):
    """It does not say whether a device is exclusive, and confirms no write: neither keeps the
    sweep from the next device. A shared one is found out by the read that follows."""
    inv.earlier = True
    held = [_add_device(inv) for _ in range(3)]
    shared = _add_device(inv, exclusive=False)
    await _insert(ACTIVE, *held, shared)
    await sweep()
    assert [inv.status(d) for d in held] == ["RESERVED"] * 3
    assert inv.status(shared) == "AVAILABLE"


async def test_a_device_two_reservations_have_is_owed_once(inv):
    """Possible for one that became exclusive while both had it (RES-CONFLICT-10)."""
    device = _add_device(inv)
    await _insert(ACTIVE, device)
    await _insert(ACTIVE, device)
    async with Session() as s:
        await svc.owe_held_devices_shown_available(s)
    assert await _owed() == [device]


async def test_a_held_device_found_again_keeps_its_count_and_its_place(inv):
    """Else one that inventory refuses would go before the others on every tick, and never
    come to its last try."""
    device = _add_device(inv)
    await _insert(ACTIVE, device)
    inv.refused = {device}
    for tick in (1, 2, 3):
        await sweep()
        async with Session() as s:
            [debt] = (await s.execute(select(OwedRelease))).scalars()
        assert debt.refusals == tick


async def test_without_a_held_device_or_a_token_nothing_is_asked(inv, monkeypatch):
    _add_device(inv)
    await sweep()
    await _insert(ACTIVE, _add_device(inv))
    monkeypatch.setattr(settings, "internal_api_token", "")
    await sweep()
    assert (inv.held_reads, inv.calls) == ([], [])


# --- an inventory of an earlier release beside this one ---------------------------------------


async def test_an_earlier_inventory_takes_the_writes_and_releases_stay_owed_until_it_is_new(
    inv, caplog
):
    """It ignores the number, so a write applied late can change a status again. A booking
    works, a release is written and tried again, and one line for each write says why."""
    inv.earlier = True
    device = _add_device(inv)
    with caplog.at_level(logging.WARNING):
        booked = await _create(device)
        assert (booked.status, inv.status(device)) == (ACTIVE, "RESERVED")
        await _cancel(booked.id)
    assert (inv.status(device), await _owed()) == ("AVAILABLE", [device])
    assert len(_actions(caplog, "device_status_write_unconfirmed")) == 2

    # The create's write, applied once more, after all of that.
    inv.apply([device], "RESERVED", "AVAILABLE", 1)
    await sweep()
    assert (inv.status(device), await _owed()) == ("AVAILABLE", [device])
    inv.earlier = False
    await sweep()
    await _assert_true_status(inv, device)
    inv.apply([device], "RESERVED", "AVAILABLE", 1)
    assert inv.status(device) == "AVAILABLE"


# --- the numbers -------------------------------------------------------------------------------


async def _counter() -> int | None:
    async with Session() as s:
        return await s.scalar(select(StatusWriteCounter.last_number))


async def test_each_write_has_a_higher_number_and_a_retry_one_of_its_own(inv):
    device = _add_device(inv)
    inv.modes = ["refuse", "refuse"]
    booked = await _create(device)
    await _cancel(booked.id)
    sent = [json.loads(c.request.content)["write_number"] for c in inv.route.calls]
    assert sent == [1, 2, 3, 4]
    assert await _counter() == 4


@pytest.mark.parametrize("path", ["create", "release"])
async def test_a_counter_behind_inventorys_numbers_moves_past_them(inv, path):
    """This database was restored from before those numbers, or made anew. Inventory leaves
    the write out and says why, and the next one is above."""
    device = _add_device(inv, status="AVAILABLE" if path == "create" else "RESERVED")
    inv.newest[device] = 4000
    if path == "create":
        assert (await _create(device)).status == ACTIVE
        assert [status for _, status in inv.calls] == ["RESERVED"] * 2
    else:
        await _cancel(await _insert(ACTIVE, device))
        assert (inv.status(device), await _owed()) == ("RESERVED", [device])
        await sweep()
    await _assert_true_status(inv, device)
    assert (await _counter(), inv.newest[device]) == (4001, 4001)


async def test_catching_up_never_moves_the_counter_back():
    async with Session() as s:
        assert await status_number.draw(s) == 1
        await s.commit()
        for number in (9, 9, 3):
            await status_number.catch_up(s, number)
        assert await status_number.draw(s) == 10


_REFUSED = svc.DeviceStatusWriteFailed("refused", answered=True)
_UNCONFIRMED = svc.StatusWriteUnconfirmed("unconfirmed", answered=True)
_OVERTAKEN = (svc.StatusWriteOutrun(40), svc.StatusWriteOutrun(50))


@pytest.mark.parametrize(
    "reserved, free, told, counter",
    [
        (_REFUSED, _UNCONFIRMED, _REFUSED, 1),
        (_UNCONFIRMED, _REFUSED, _REFUSED, 1),
        (_UNCONFIRMED, _OVERTAKEN[0], _OVERTAKEN[0], 40),
        (*_OVERTAKEN, _OVERTAKEN[0], 50),
        (*reversed(_OVERTAKEN), _OVERTAKEN[1], 50),
    ],
)
async def test_when_both_writes_fail_the_caller_hears_of_the_one_not_taken(
    inv, monkeypatch, reserved, free, told, counter
):
    """An unconfirmed write is taken, and a hold goes on after it, so it never hides the other.
    The counter moves past the higher of two numbers."""
    held, ended = _add_device(inv), _add_device(inv, status="RESERVED")
    await _insert(ACTIVE, held)
    failures = {"RESERVED": reserved, "AVAILABLE": free}

    async def fails(device_ids, status, number):
        raise failures[status]

    monkeypatch.setattr(svc, "_update_device_statuses", fails)
    async with Session() as s:
        with pytest.raises(svc.DeviceStatusWriteFailed) as raised:
            await svc.write_device_statuses(s, [held, ended])
    assert raised.value is told
    assert await _counter() == counter


async def test_a_write_whose_read_of_the_holders_failed_sends_nothing_and_is_made_again(
    inv, monkeypatch
):
    """Its number is used up, since that is committed before the read."""
    device = _add_device(inv, status="RESERVED")
    rid = await _insert(ACTIVE, device)
    real = svc._devices_a_reservation_holds

    async def broken(db, device_ids):
        raise RuntimeError("no database")

    monkeypatch.setattr(svc, "_devices_a_reservation_holds", broken)
    await _cancel(rid)
    assert (inv.calls, await _owed(), await _counter()) == ([], [device], 1)
    monkeypatch.setattr(svc, "_devices_a_reservation_holds", real)
    await sweep()
    assert (inv.status(device), await _counter()) == ("AVAILABLE", 2)


# --- the wires go first (issue #2282) -----------------------------------------------------------


def _note_order(inv, monkeypatch, fork_step):
    order = []
    for module in (svc, expiration):

        async def fork(*args, **kwargs):
            order.append("fork")

        monkeypatch.setattr(module, fork_step, fork)

    async def status():
        order.append(inv.calls[-1][1])

    inv.on_call = status
    return order


async def _by_cancel(inv, device):
    await _cancel(await _insert(ACTIVE, device))


async def _by_early_release(inv, device):
    async with Session() as s:
        await svc.release_reservation(s, await _insert(ACTIVE, device), OWNER, "t")


async def _by_its_end_time(inv, device):
    rid = await _insert(ACTIVE, device)
    async with Session() as s:
        past = NOW - timedelta(minutes=1)
        await s.execute(update(Reservation).where(Reservation.id == rid).values(end_time=past))
        await s.commit()
    await expiration._run_expiration_cycle()


async def _by_a_failed_provision(inv, device):
    async with Session() as s:
        rid = await _insert(PROVISION, device)
        await svc.apply_provision_result(s, rid, succeeded=False, device_ids=[])


@pytest.mark.parametrize(
    "end", [_by_cancel, _by_early_release, _by_its_end_time, _by_a_failed_provision]
)
async def test_the_fork_is_archived_before_its_devices_are_released(inv, monkeypatch, end):
    """So a device shown AVAILABLE has no port left claimed by the reservation that had it."""
    device = _add_device(inv, status="RESERVED")
    order = _note_order(inv, monkeypatch, "_archive_reservation_fork_best_effort")
    await end(inv, device)
    assert order == ["fork", "AVAILABLE"]


@pytest.mark.parametrize("path", ["cancel", "release", "failed provision"])
async def test_a_request_holds_no_transaction_while_its_fork_is_archived(inv, monkeypatch, path):
    """Cabling may take three times 10 seconds to answer (RES-POOL-1)."""
    status = PROVISION if path == "failed provision" else ACTIVE
    rid = await _insert(status, _add_device(inv, status="RESERVED"))
    seen = []
    async with Session() as s:

        async def fork(reservation_id):
            seen.append((reservation_id, s.in_transaction()))

        monkeypatch.setattr(svc, "_archive_reservation_fork_best_effort", fork)
        if path == "cancel":
            await svc.cancel_reservation(s, rid, OWNER, "t")
        elif path == "release":
            await svc.release_reservation(s, rid, OWNER, "t")
        else:
            await svc.apply_provision_result(s, rid, succeeded=False, device_ids=[])
    assert seen == [(rid, False)]


async def test_an_edit_takes_the_wires_out_of_the_fork_before_it_releases_a_device(
    inv, monkeypatch
):
    kept, taken_off = _add_device(inv, status="RESERVED"), _add_device(inv, status="RESERVED")
    added = _add_device(inv)
    order = _note_order(inv, monkeypatch, "_prune_removed_devices_from_fork_best_effort")
    await _edit(await _insert(ACTIVE, kept, taken_off), kept, added)
    assert order == ["RESERVED", "fork", "AVAILABLE"]


@pytest.mark.parametrize("answer", [500, 404, 409])
@pytest.mark.parametrize("end", [_by_cancel, None])
async def test_a_fork_call_that_fails_holds_no_device_back(inv, monkeypatch, end, answer):
    """The device is released right after it, and the fork's own repair goes on."""
    device, kept = _add_device(inv, status="RESERVED"), _add_device(inv, status="RESERVED")
    inv.cabling_answer = answer
    if end is not None:
        await end(inv, device)
    else:
        rid = await _insert(ACTIVE, kept, device)
        monkeypatch.setattr(svc, "_tell_device_set", _nothing)
        await _edit(rid, kept)
    assert (inv.status(device), await _owed()) == ("AVAILABLE", [])


async def _nothing(*args, **kwargs):
    return None
