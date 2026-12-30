"""A release inventory did not take stays owed, and the sweep repeats it until inventory
has taken it (issue #2384, RES-HOLD-12, RES-HOLD-13). A release, the first or a repeated
one, changes a device from RESERVED to AVAILABLE and from no other status (issue #2531).

An exclusive device is RESERVED in inventory only while a reservation in PENDING_PROVISION
or ACTIVE has it. ENDINGS is every way such a hold ends; each is run with inventory away
at the release, and with inventory well, through the real route or the real sweep, over the
fake device table of `tests/_inventory_stand_in.py`, and the assertions are about that table
and about `owed_releases`. The order against a concurrent booking is proven on PostgreSQL by
test_owed_release_live_pg.py.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import herd_common.retry as retry_module
import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.owed_release import OwedRelease
from app.models.reservation import (
    ENDED_STATUSES,
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationUpdate
from app.services import owed_release
from app.services import reservation_service as svc
from app.tasks import expiration
from herd_common.logging import JSONFormatter
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer
from tests._inventory_stand_in import Inventory, device_record

Session = async_sessionmaker(engine, expire_on_commit=False)

TOKEN = "internal-token-2384"
OWNER = uuid.uuid4()
PENDING = ReservationStatus.PENDING
PROVISION = ReservationStatus.PENDING_PROVISION
ACTIVE = ReservationStatus.ACTIVE
HOUR = timedelta(hours=1)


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
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    with respx.mock(assert_all_called=False) as router:
        inventory = Inventory(router, {})
        inventory.away_at_the_end = True
        yield inventory


@pytest.fixture
async def client():
    async def sessions():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = sessions
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "admin",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _add_device(inv, status="RESERVED", **kwargs) -> uuid.UUID:
    device_id = uuid.uuid4()
    inv.devices[device_id] = device_record(device_id, status=status, **kwargs)
    return device_id


async def _insert(status, device_ids, *, start=None, end=None, **fields) -> uuid.UUID:
    async with Session() as s:
        row = Reservation(
            id=uuid.uuid4(),
            user_id=OWNER,
            device_ids=list(device_ids),
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start or NOW - HOUR,
            end_time=end or NOW + HOUR,
            status=status,
            **fields,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _owed() -> set[tuple[uuid.UUID, uuid.UUID]]:
    async with Session() as s:
        rows = (await s.execute(select(OwedRelease))).scalars()
        return {(r.reservation_id, r.device_id) for r in rows}


async def _debt(rid, device_id) -> OwedRelease:
    async with Session() as s:
        return await s.get(OwedRelease, (rid, device_id))


async def _owe(rid, *device_ids):
    async with Session() as s:
        await owed_release.owe(s, rid, device_ids)
        await s.commit()


async def _status_of(rid) -> ReservationStatus:
    async with Session() as s:
        return await s.scalar(select(Reservation.status).where(Reservation.id == rid))


async def _force(rid, **values):
    async with Session() as s:
        await s.execute(update(Reservation).where(Reservation.id == rid).values(**values))
        await s.commit()


def _booking(*device_ids) -> dict:
    return {
        "device_ids": [str(d) for d in device_ids],
        "purpose": "t",
        "start_time": NOW.isoformat(),
        "end_time": (NOW + HOUR).isoformat(),
    }


def _actions(caplog, action):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


sweep = expiration._run_owed_release_reconcile


# --- every way a hold ends ----------------------------------------------------------------
#
# Each takes the device (RESERVED for the reservation), ends the hold, and returns the
# reservation's id. Inventory does not take the release, unless the test has cleared
# `inv.away_at_the_end`.


def _refuses(inv) -> list[str]:
    return ["refuse"] if inv.away_at_the_end else []


async def _cancel(inv, client, device):
    rid = await _insert(ACTIVE, [device])
    inv.down = inv.away_at_the_end
    assert (await client.delete(f"/{rid}")).status_code == 204
    return rid


async def _cancel_while_provisioning(inv, client, device):
    rid = await _insert(PROVISION, [device])
    inv.down = inv.away_at_the_end
    assert (await client.delete(f"/{rid}")).status_code == 204
    return rid


async def _early_release(inv, client, device):
    rid = await _insert(ACTIVE, [device])
    inv.down = inv.away_at_the_end
    resp = await client.put(f"/{rid}/release")
    assert (resp.status_code, resp.json()["status"]) == (200, "COMPLETED")
    return rid


async def _taken_off_by_an_edit(inv, client, device):
    kept = _add_device(inv)
    rid = await _insert(ACTIVE, [device, kept])
    inv.down = inv.away_at_the_end
    resp = await client.patch(f"/{rid}", json={"device_ids": [str(kept)]})
    assert (resp.status_code, resp.json()["status"]) == (200, "ACTIVE")
    return rid


async def _failed_provision(inv, client, device):
    rid = await _insert(PROVISION, [device])
    inv.down = inv.away_at_the_end
    resp = await client.post(
        f"/internal/{rid}/provision-result",
        json={"succeeded": False, "device_ids": []},
        headers={"X-Internal-Token": TOKEN},
    )
    assert (resp.status_code, resp.json()["status"]) == (200, "FAILED")
    return rid


async def _provision_timeout(inv, client, device):
    long_ago = NOW - timedelta(seconds=settings.provision_timeout_seconds + 60)
    rid = await _insert(PROVISION, [device], provision_started_at=long_ago)
    async with Session() as s:
        s.add(ReservationDynamicRequest(reservation_id=rid, template_id=uuid.uuid4()))
        await s.commit()
    inv.down = inv.away_at_the_end
    await expiration._run_expiration_cycle()
    assert await _status_of(rid) == ReservationStatus.FAILED
    return rid


async def _restart_backstop(inv, client, device):
    long_ago = NOW - timedelta(seconds=settings.provision_timeout_seconds + 60)
    rid = await _insert(PROVISION, [device], provision_started_at=long_ago)
    inv.down = inv.away_at_the_end
    await expiration._run_expiration_cycle()
    assert await _status_of(rid) == PENDING
    # Not due again before its device is looked at: a claim would hold it anew.
    await _force(rid, start_time=NOW + HOUR, end_time=NOW + 2 * HOUR)
    return rid


async def _end_time_reached(inv, client, device):
    rid = await _insert(ACTIVE, [device], start=NOW - 2 * HOUR, end=NOW - HOUR)
    inv.down = inv.away_at_the_end
    await expiration._run_expiration_cycle()
    assert await _status_of(rid) == ReservationStatus.COMPLETED
    return rid


async def _create_whose_answers_were_lost(inv, client, device):
    inv.devices[device]["status"] = "AVAILABLE"
    inv.modes = ["lost"] * 3 + _refuses(inv)
    resp = await client.post("/", json=_booking(device))
    assert resp.status_code == 503
    async with Session() as s:
        [rid] = await s.scalars(select(Reservation.id))
    assert await _status_of(rid) == ReservationStatus.FAILED
    inv.down = inv.away_at_the_end
    return rid


async def _create_that_lost_to_a_cancel(inv, client, device):
    """The cancel's own release comes first and is taken; then the create's RESERVED is
    written, which the create has to take back."""
    inv.devices[device]["status"] = "AVAILABLE"
    inv.modes = ["ok", "ok"] + _refuses(inv)
    cancelled = []

    async def cancel_during_the_flip():
        if cancelled:
            return
        async with Session() as s:
            cancelled.append(await s.scalar(select(Reservation.id)))
        assert (await client.delete(f"/{cancelled[0]}")).status_code == 204

    inv.on_call = cancel_during_the_flip
    resp = await client.post("/", json=_booking(device))
    assert resp.json()["status"] == "CANCELLED"
    inv.down = inv.away_at_the_end
    return cancelled[0]


async def _scheduled_activation_that_failed(inv, client, device):
    rid = await _insert(PENDING, [device])
    inv.modes = ["lost"] * 3 + _refuses(inv)
    await expiration._run_expiration_cycle()
    assert await _status_of(rid) == PENDING
    await _force(rid, start_time=NOW + HOUR, end_time=NOW + 2 * HOUR)
    inv.down = inv.away_at_the_end
    return rid


async def _added_device_of_a_row_that_ended(inv, client, device):
    """The row ended while the edit was still reserving what it had added."""
    rid = await _insert(ReservationStatus.COMPLETED, [device])
    inv.modes = ["ok"] + _refuses(inv)
    async with Session() as s:
        await svc._hold_added_devices_after_edit(s, rid, [device], OWNER)
    inv.down = inv.away_at_the_end
    return rid


ENDINGS = [
    _cancel,
    _cancel_while_provisioning,
    _early_release,
    _taken_off_by_an_edit,
    _failed_provision,
    _provision_timeout,
    _restart_backstop,
    _end_time_reached,
    _create_whose_answers_were_lost,
    _create_that_lost_to_a_cancel,
    _scheduled_activation_that_failed,
    _added_device_of_a_row_that_ended,
]
every_ending = pytest.mark.parametrize("ending", ENDINGS, ids=lambda f: f.__name__.strip("_"))


@every_ending
async def test_the_device_is_released_once_inventory_answers_again(inv, client, ending):
    device = _add_device(inv)
    rid = await ending(inv, client, device)
    assert inv.status(device) == "RESERVED"
    assert await _owed() == {(rid, device)}

    for _ in range(3):
        await sweep()
    assert inv.status(device) == "RESERVED"
    assert await _owed() == {(rid, device)}

    inv.down = False
    await sweep()
    assert inv.status(device) == "AVAILABLE"
    assert await _owed() == set()

    before = len(inv.calls)
    await sweep()
    assert len(inv.calls) == before


@every_ending
@pytest.mark.parametrize("holder_status", [PROVISION, ACTIVE])
async def test_a_device_a_new_holder_has_is_left_to_it(inv, client, ending, holder_status, caplog):
    """The debt was written before the new holder booked and is looked at after."""
    device = _add_device(inv)
    rid = await ending(inv, client, device)
    holder = await _insert(holder_status, [device])
    inv.down = False
    inv.calls.clear()

    with caplog.at_level(logging.INFO):
        await sweep()
    assert inv.status(device) == "RESERVED"
    assert inv.released() == []
    assert await _owed() == set()
    [skip] = _actions(caplog, "release_skipped_device_held")
    assert (skip.reservation_id, skip.device_id) == (str(rid), str(device))

    # The device is the holder's now: its own end releases it.
    assert (await client.delete(f"/{holder}")).status_code == 204
    assert inv.status(device) == "AVAILABLE"
    assert await _owed() == set()


@pytest.mark.parametrize("holder_status", [PROVISION, ACTIVE])
async def test_a_release_applied_after_the_new_holders_write_is_put_right(inv, holder_status):
    """Inventory applied a try it had not answered in time, over the new holder's RESERVED.
    The debt is still there, so the next tick finds the device AVAILABLE with a holder."""
    device = _add_device(inv, status="AVAILABLE")
    await _owe(uuid.uuid4(), device)
    await _insert(holder_status, [device])
    await sweep()
    assert inv.calls == [([str(device)], "RESERVED")]
    assert inv.status(device) == "RESERVED"
    assert await _owed() == set()


@pytest.mark.parametrize("status", ["MAINTENANCE", "OFFLINE"])
async def test_an_admins_status_on_a_device_with_a_holder_stands(inv, status):
    device = _add_device(inv, status=status)
    await _owe(uuid.uuid4(), device)
    await _insert(ACTIVE, [device])
    await sweep()
    assert (inv.calls, inv.status(device)) == ([], status)
    assert await _owed() == set()


@pytest.mark.parametrize("applied_late", [True, False])
async def test_a_held_device_that_cannot_be_read_stays_owed(inv, applied_late):
    """An outage: a try got no answer, a booking has the device since, and the next try
    cannot read it. The earlier write can still be applied, so the debt outlives this one."""
    device = _add_device(inv)
    rid = uuid.uuid4()
    await _owe(rid, device)
    await _insert(PROVISION, [device])
    inv.down = True
    await sweep()
    assert await _owed() == {(rid, device)}
    assert (await _debt(rid, device)).refusals == 0

    inv.down = False
    if applied_late:
        inv.devices[device]["status"] = "AVAILABLE"
    await sweep()
    assert inv.calls == ([([str(device)], "RESERVED")] if applied_late else [])
    assert inv.status(device) == "RESERVED"
    assert await _owed() == set()


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("status", ["RESERVED", "MAINTENANCE", "OFFLINE"])
async def test_a_repeated_try_writes_nothing_to_a_device_it_cannot_read(
    inv, monkeypatch, status, answered
):
    """Nobody has the device, and an admin may have set it since the hold ended. The try that
    can read it releases it, or leaves the admin's status alone."""
    device, rid = _add_device(inv, status=status), uuid.uuid4()
    await _owe(rid, device)
    failure = svc.UpstreamBodyUnusable(svc.WRONG_FIELD) if answered else httpx.ReadTimeout("t")

    async def unread(device_ids):
        return [failure for _ in device_ids]

    with monkeypatch.context() as patched:
        patched.setattr(svc, "_fetch_devices_best_effort", unread)
        await sweep()
    assert inv.calls == []
    assert (await _debt(rid, device)).refusals == int(answered)
    await sweep()
    assert inv.status(device) == ("AVAILABLE" if status == "RESERVED" else status)
    assert await _owed() == set()


async def test_a_held_device_whose_read_is_an_error_answer_counts_as_a_refused_try(
    inv, monkeypatch
):
    device, rid = _add_device(inv), uuid.uuid4()
    await _owe(rid, device)
    await _insert(ACTIVE, [device])

    async def unusable(device_ids):
        return [svc.UpstreamBodyUnusable(svc.WRONG_FIELD) for _ in device_ids]

    monkeypatch.setattr(svc, "_fetch_devices_best_effort", unusable)
    await sweep()
    assert inv.calls == []
    assert (await _debt(rid, device)).refusals == 1


async def test_a_first_try_leaves_a_held_device_it_cannot_read_to_the_sweep(inv, client):
    """An earlier try of this reservation may still be applied over the holder's RESERVED."""
    device = _add_device(inv)
    rid = await _insert(ACTIVE, [device])
    await _insert(ACTIVE, [device])
    inv.down = True
    assert (await client.delete(f"/{rid}")).status_code == 204
    assert await _owed() == {(rid, device)}
    inv.down = False
    inv.devices[device]["status"] = "AVAILABLE"
    await sweep()
    assert (inv.status(device), await _owed()) == ("RESERVED", set())


async def test_a_first_try_sets_a_held_device_that_reads_available_reserved_again(inv, client):
    """As a repeated try does. The request's other device is released first."""
    device, other = _add_device(inv, status="AVAILABLE"), _add_device(inv)
    rid = await _insert(ACTIVE, [device, other])
    await _insert(ACTIVE, [device])
    assert (await client.delete(f"/{rid}")).status_code == 204
    assert inv.calls == [([str(other)], "AVAILABLE"), ([str(device)], "RESERVED")]
    assert inv.conditions == ["RESERVED", "AVAILABLE"]
    assert (inv.status(device), inv.status(other)) == ("RESERVED", "AVAILABLE")
    assert await _owed() == set()


@every_ending
async def test_a_device_inventory_no_longer_has_is_settled_with_no_write(inv, client, ending):
    device = _add_device(inv)
    await ending(inv, client, device)
    del inv.devices[device]
    inv.down = False
    inv.calls.clear()
    await sweep()
    assert inv.calls == []
    assert await _owed() == set()


async def test_a_reservation_that_holds_its_device_again_keeps_it(inv, client):
    """The restart backstop puts a row back to PENDING, and a later tick claims it again:
    the debt of the first hold must not release the device of the second."""
    device = _add_device(inv)
    rid = await _restart_backstop(inv, client, device)
    await _force(rid, start_time=NOW - HOUR, end_time=NOW + HOUR)
    inv.down = False
    await expiration._run_expiration_cycle()
    assert (await _status_of(rid), inv.status(device)) == (ACTIVE, "RESERVED")
    inv.calls.clear()
    await sweep()
    assert (inv.status(device), inv.calls) == ("RESERVED", [])
    assert await _owed() == set()


async def test_a_pending_booking_is_no_holder(inv, client):
    device = _add_device(inv)
    await _cancel(inv, client, device)
    await _insert(PENDING, [device], start=NOW + HOUR, end=NOW + 2 * HOUR)
    inv.down = False
    await sweep()
    assert inv.status(device) == "AVAILABLE"


async def test_after_the_sweep_the_device_can_be_booked_from_now(inv, client):
    """Functional: cancel with inventory away, one sweep, and a booking that starts now."""
    device = _add_device(inv, status="AVAILABLE")
    first = await client.post("/", json=_booking(device))
    assert (first.status_code, first.json()["status"]) == (201, "ACTIVE")
    inv.down = True
    assert (await client.delete(f"/{first.json()['id']}")).status_code == 204
    inv.down = False
    refused = await client.post("/", json=_booking(device))
    assert refused.status_code == 422
    assert "not available" in refused.json()["detail"]

    await sweep()
    second = await client.post("/", json=_booking(device))
    assert (second.status_code, second.json()["status"]) == (201, "ACTIVE")
    assert inv.status(device) == "RESERVED"
    await sweep()
    assert inv.status(device) == "RESERVED"


# --- the debt goes with the change that ends the hold --------------------------------------


@pytest.mark.parametrize("ending", ENDINGS[:9], ids=lambda f: f.__name__.strip("_"))
async def test_a_stop_between_the_commit_and_the_release_loses_nothing(
    inv, client, ending, monkeypatch
):
    """The process goes away right after the commit: no try is made at all."""
    device = _add_device(inv)

    async def never(*args, **kwargs):
        return None

    monkeypatch.setattr(svc, "_release_exclusive_devices_best_effort", never)
    monkeypatch.setattr(expiration, "_release_exclusive_devices_best_effort", never)
    rid = await ending(inv, client, device)
    assert await _owed() == {(rid, device)}
    monkeypatch.undo()
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    inv.down = False
    inv.modes = []
    await sweep()
    assert inv.status(device) == "AVAILABLE"


@pytest.mark.parametrize("leaving", list(ReservationStatus))
@pytest.mark.parametrize("entering", list(ReservationStatus))
async def test_a_claim_owes_the_devices_exactly_when_it_ends_their_hold(leaving, entering):
    device = uuid.uuid4()
    rid = await _insert(leaving, [device])
    ended_at = NOW if entering in ENDED_STATUSES else None
    async with Session() as s:
        assert await svc._claim_status_transition(s, rid, (leaving,), entering, ended_at=ended_at)
        await s.commit()
    holding = {PROVISION, ACTIVE}
    ends = leaving in holding and entering not in holding
    assert await _owed() == ({(rid, device)} if ends else set())


async def test_a_lost_or_rolled_back_claim_owes_nothing():
    device = uuid.uuid4()
    rid = await _insert(ReservationStatus.COMPLETED, [device])
    async with Session() as s:
        assert not await svc._claim_status_transition(
            s, rid, (ACTIVE,), ReservationStatus.CANCELLED, ended_at=NOW
        )
        await s.commit()
    held = await _insert(ACTIVE, [device])
    async with Session() as s:
        assert await svc._claim_status_transition(
            s, held, (ACTIVE,), ReservationStatus.CANCELLED, ended_at=NOW
        )
        await s.rollback()
    assert await _owed() == set()


async def test_an_edit_cabling_refuses_owes_nothing(inv, client, edits_tell_cabling):
    device, kept = _add_device(inv), _add_device(inv)
    rid = await _insert(ACTIVE, [device, kept])
    inv.cabling_answer = 500
    resp = await client.patch(f"/{rid}", json={"device_ids": [str(kept)]})
    assert resp.status_code == 503
    assert await _owed() == set()
    assert inv.calls == []


async def test_an_edit_of_a_pending_reservation_owes_nothing(inv, client):
    device, kept = _add_device(inv), _add_device(inv)
    rid = await _insert(PENDING, [device, kept], start=NOW + HOUR, end=NOW + 2 * HOUR)
    resp = await client.patch(f"/{rid}", json={"device_ids": [str(kept)]})
    assert resp.status_code == 200
    assert await _owed() == set()
    assert inv.calls == []


async def test_a_device_taken_off_while_the_edit_that_added_it_reserves_it(inv):
    """The later edit has released the device before the earlier one's RESERVED lands, and
    the row stays ACTIVE: the earlier edit puts back what the row no longer has, only that."""
    kept = _add_device(inv)
    added, other = (_add_device(inv, status="AVAILABLE") for _ in range(2))
    rid = await _insert(ACTIVE, [kept])

    async def edit(*devices):
        async with Session() as s:
            body = ReservationUpdate(device_ids=list(devices))
            await svc.update_reservation(s, rid, OWNER, body, token="t")

    async def take_one_off():
        inv.on_call = None
        await edit(kept, other)
        assert inv.status(added) == "AVAILABLE"

    inv.on_call = take_one_off
    await edit(kept, added, other)
    assert (inv.status(added), inv.status(other)) == ("AVAILABLE", "RESERVED")
    assert await _owed() == set()


@pytest.mark.parametrize("taken_off", [True, False])
async def test_an_edit_that_cannot_read_what_its_row_holds_releases_what_nobody_does(
    inv, monkeypatch, taken_off
):
    """The read after the RESERVED fails once. The edit answers all the same, and the added
    device is put back only when no reservation has it."""
    kept, added = _add_device(inv), _add_device(inv, status="AVAILABLE")
    rid = await _insert(ACTIVE, [kept])
    real = svc.AsyncSession

    async def edit(*devices):
        async with Session() as s:
            body = ReservationUpdate(device_ids=list(devices))
            return await svc.update_reservation(s, rid, OWNER, body, token="t")

    def fails_once(*args, **kwargs):
        monkeypatch.setattr(svc, "AsyncSession", real)
        raise ConnectionError("no connection")

    async def meanwhile():
        inv.on_call = None
        if taken_off:
            await edit(kept)
        monkeypatch.setattr(svc, "AsyncSession", fails_once)

    inv.on_call = meanwhile
    assert set((await edit(kept, added)).device_ids) == {kept, added}
    assert svc.AsyncSession is real
    assert inv.status(added) == ("AVAILABLE" if taken_off else "RESERVED")
    assert await _owed() == set()


@pytest.mark.parametrize("booked_since", [False, True])
@pytest.mark.parametrize("mode", ["reject", "unreachable"])
async def test_a_create_that_reserved_nothing_leaves_its_release_to_the_sweep(
    inv, client, mode, booked_since
):
    """The request itself asks for no AVAILABLE. The sweep changes nothing, whether the device
    is free or another reservation has it by then."""
    device = _add_device(inv, status="AVAILABLE")
    inv.modes = [mode] * 3
    assert (await client.post("/", json=_booking(device))).status_code == 503
    assert {d for _, d in await _owed()} == {device}
    if booked_since:
        assert (await client.post("/", json=_booking(device))).json()["status"] == "ACTIVE"
    assert inv.released() == []
    status = inv.status(device)
    await sweep()
    assert await _owed() == set()
    assert inv.status(device) == status == ("RESERVED" if booked_since else "AVAILABLE")
    _assert_only_reserved_is_released(inv, writes=not booked_since)


@pytest.mark.parametrize("mode", ["reject", "unreachable"])
async def test_a_debt_settled_for_a_create_that_reserved_nothing_is_not_lost(inv, client, mode):
    """An earlier reservation's release is settled because a create has the device; every
    write of that create is then refused. The device still reads RESERVED."""
    device = _add_device(inv, status="AVAILABLE")
    earlier = uuid.uuid4()

    async def an_earlier_release_meets_the_create():
        inv.on_call = None
        inv.devices[device]["status"] = "RESERVED"
        await _owe(earlier, device)
        await sweep()
        assert await _owed() == set()

    inv.on_call = an_earlier_release_meets_the_create
    inv.modes = [mode] * 3
    assert (await client.post("/", json=_booking(device))).status_code == 503
    await sweep()
    assert inv.status(device) == "AVAILABLE"
    assert await _owed() == set()


async def test_with_inventory_well_one_write_settles_every_device_at_once(inv, client):
    """Two exclusive devices, a shared one, and one that is gone: one status batch, of the
    exclusive ones, in the request itself, and nothing left owed."""
    first, second = _add_device(inv), _add_device(inv)
    shared = _add_device(inv, status="AVAILABLE", exclusive=False)
    rid = await _insert(ACTIVE, [first, second, shared, uuid.uuid4()])
    assert (await client.delete(f"/{rid}")).status_code == 204
    [(sent, status)] = inv.calls
    assert (sorted(sent), status) == (sorted([str(first), str(second)]), "AVAILABLE")
    assert await _owed() == set()


async def test_a_request_tries_the_release_once(inv, client, caplog):
    device = _add_device(inv)
    rid = await _insert(ACTIVE, [device])
    inv.mode = "refuse"
    with caplog.at_level(logging.ERROR):
        assert (await client.delete(f"/{rid}")).status_code == 204
    assert inv.released() == [str(device)]
    [line] = _actions(caplog, "reservation_cancel_release_failed")
    assert line.getMessage().startswith(
        f"Reservation cancel: inventory release not done for {rid}; the sweep repeats it"
    )
    assert line.device_ids == [str(device)]


async def test_a_shared_device_is_settled_with_no_write_once_it_can_be_read(inv, client):
    """With inventory away nobody knows it is shared, so it is owed like the others."""
    shared = _add_device(inv, status="MAINTENANCE", exclusive=False)
    rid = await _insert(ACTIVE, [shared])
    inv.down = True
    await client.delete(f"/{rid}")
    assert await _owed() == {(rid, shared)}
    inv.down = False
    inv.calls.clear()
    await sweep()
    assert (inv.status(shared), inv.calls) == ("MAINTENANCE", [])
    assert await _owed() == set()


# --- what a release changes (issue #2531) ---------------------------------------------------

STATUSES = ["RESERVED", "AVAILABLE", "MAINTENANCE", "OFFLINE"]
every_status = pytest.mark.parametrize("status", STATUSES)


def _after(status: str) -> str:
    return "AVAILABLE" if status == "RESERVED" else status


def _set_when_read(inv, device, status):
    """An admin sets the device's status before each read of it, so after whatever the path
    itself wrote and before what its release goes by."""

    def set_it():
        inv.devices[device]["status"] = status

    inv.before_read = set_it


def _assert_only_reserved_is_released(inv, writes: bool = True):
    """Every AVAILABLE is asked for RESERVED devices only, and none is when `writes` is
    False."""
    asked = [c for (_, to), c in zip(inv.calls, inv.conditions, strict=True) if to == "AVAILABLE"]
    assert set(asked) == ({"RESERVED"} if writes else set())


@every_ending
@every_status
async def test_a_first_try_changes_only_a_reserved_device(inv, client, ending, status):
    """With inventory well. An admin's status outlasts the reservation, and the release is
    settled."""
    device = _add_device(inv)
    inv.away_at_the_end = False
    _set_when_read(inv, device, status)
    await ending(inv, client, device)
    assert inv.status(device) == _after(status)
    assert await _owed() == set()
    _assert_only_reserved_is_released(inv)


@every_ending
@every_status
async def test_a_status_somebody_set_meanwhile_stands(inv, client, ending, status):
    """The same of a repeated try, the first having come while inventory was away."""
    device = _add_device(inv)
    await ending(inv, client, device)
    inv.down = False
    inv.devices[device]["status"] = status
    inv.calls.clear()
    inv.conditions.clear()
    await sweep()
    assert inv.status(device) == _after(status)
    assert await _owed() == set()
    _assert_only_reserved_is_released(inv)


@every_ending
@every_status
@pytest.mark.parametrize("answer", ["no answer", "error"])
async def test_a_first_try_leaves_a_device_it_cannot_read_to_the_sweep(
    inv, client, ending, status, answer
):
    """Whatever its status is: nothing is written, the release stays owed, and the first try
    that can read the device ends it."""
    device = _add_device(inv)
    inv.away_at_the_end = False
    inv.unread[device] = answer
    rid = await ending(inv, client, device)
    assert (inv.status(device), inv.released()) == ("RESERVED", [])
    assert await _owed() == {(rid, device)}

    inv.devices[device]["status"] = status
    await sweep()
    assert inv.status(device) == status
    assert await _owed() == {(rid, device)}
    inv.unread.clear()
    await sweep()
    assert inv.status(device) == _after(status)
    assert await _owed() == set()


async def test_a_device_that_cannot_be_read_holds_back_no_other(inv, client):
    read, unread, by_admin = _add_device(inv), _add_device(inv), _add_device(inv)
    inv.devices[by_admin]["status"] = "OFFLINE"
    inv.unread[unread] = "error"
    rid = await _insert(ACTIVE, [read, unread, by_admin])
    assert (await client.delete(f"/{rid}")).status_code == 204
    [(asked, to)] = inv.calls
    assert (set(asked), to, inv.conditions) == (
        {str(read), str(by_admin)},
        "AVAILABLE",
        ["RESERVED"],
    )
    assert [inv.status(d) for d in (read, unread, by_admin)] == ["AVAILABLE", "RESERVED", "OFFLINE"]
    assert await _owed() == {(rid, unread)}


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize(
    ("reads", "becomes", "held", "ends"),
    [
        ("RESERVED", "MAINTENANCE", False, "MAINTENANCE"),
        ("RESERVED", "OFFLINE", False, "OFFLINE"),
        ("AVAILABLE", "MAINTENANCE", True, "MAINTENANCE"),
        ("AVAILABLE", "OFFLINE", True, "OFFLINE"),
        # Nobody's by now, and a RESERVED was on its way when the device was read.
        ("AVAILABLE", "RESERVED", False, "AVAILABLE"),
        ("MAINTENANCE", "RESERVED", False, "AVAILABLE"),
        ("OFFLINE", "RESERVED", False, "AVAILABLE"),
        ("AVAILABLE", "RESERVED", True, "RESERVED"),
        ("MAINTENANCE", "RESERVED", True, "RESERVED"),
    ],
)
async def test_a_status_set_between_the_read_and_the_write(
    inv, repeated, reads, becomes, held, ends
):
    """Inventory judges the status it has when it writes, not the one the release read."""
    device, rid = _add_device(inv, status=reads), uuid.uuid4()
    await _owe(rid, device)
    if held:
        await _insert(ACTIVE, [device])

    async def somebody_sets_it():
        inv.devices[device]["status"] = becomes

    inv.on_read = somebody_sets_it
    async with Session() as s:
        await svc.release_owed_devices(s, rid, [device], context_label="t", repeated=repeated)
    assert inv.status(device) == ends
    assert await _owed() == set()


@every_status
@pytest.mark.parametrize(("mode", "counted"), [("refuse", 2), ("reject", 2), ("unreachable", 0)])
async def test_a_release_inventory_does_not_take_stays_owed_whatever_the_device_reads(
    inv, status, mode, counted
):
    """Inventory's answer to the write settles the debt, not the status that was read. Only an
    error answer counts toward the last try."""
    device, rid = _add_device(inv, status=status), uuid.uuid4()
    await _owe(rid, device)
    inv.mode = mode
    for _ in range(2):
        await sweep()
    assert (inv.status(device), await _owed()) == (status, {(rid, device)})
    assert (await _debt(rid, device)).refusals == counted
    inv.mode = "ok"
    await sweep()
    assert (inv.status(device), await _owed()) == (_after(status), set())


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("mode", ["refuse", "reject", "unreachable"])
async def test_a_reserved_again_that_inventory_does_not_take_stays_owed(inv, mode, repeated):
    """Settled there, nothing would set the holder's device RESERVED before that holder ends."""
    device, rid = _add_device(inv, status="AVAILABLE"), uuid.uuid4()
    await _owe(rid, device)
    await _insert(ACTIVE, [device])
    inv.modes = [mode]
    async with Session() as s:
        with pytest.raises(svc.DeviceStatusWriteFailed):
            await svc.release_owed_devices(s, rid, [device], context_label="t", repeated=repeated)
    assert (inv.status(device), await _owed()) == ("AVAILABLE", {(rid, device)})
    await sweep()
    assert (inv.status(device), await _owed()) == ("RESERVED", set())


@pytest.mark.parametrize(
    ("repeated", "order"), [(False, ["read", "locks"]), (True, ["locks", "read", "locks"])]
)
async def test_only_a_repeated_try_takes_the_locks_before_it_reads(
    inv, monkeypatch, repeated, order
):
    """A request, whose try is a first one, does not hold the locks while it reads (RES-HOLD-13)."""
    device, rid, steps = _add_device(inv), uuid.uuid4(), []
    await _owe(rid, device)

    async def takes_them(db, device_ids):
        steps.append("locks")

    monkeypatch.setattr(svc, "_acquire_device_locks", takes_them)
    inv.before_read = lambda: steps.append("read")
    async with Session() as s:
        await svc.release_owed_devices(s, rid, [device], context_label="t", repeated=repeated)
    assert steps == order
    assert (inv.status(device), await _owed()) == ("AVAILABLE", set())


async def test_a_device_set_maintenance_while_reserved_cannot_be_booked_after(inv, client):
    """RES-CREATE-11 judges a booking that starts now by the status the release left."""
    device = _add_device(inv, status="AVAILABLE")
    booked = (await client.post("/", json=_booking(device))).json()
    assert (booked["status"], inv.status(device)) == ("ACTIVE", "RESERVED")
    inv.devices[device]["status"] = "MAINTENANCE"
    assert (await client.delete(f"/{booked['id']}")).status_code == 204
    assert (inv.status(device), await _owed()) == ("MAINTENANCE", set())
    refused = await client.post("/", json=_booking(device))
    assert refused.status_code == 422
    assert "not available" in refused.text


# --- the repeated try ---------------------------------------------------------------------


async def test_a_refused_device_holds_back_no_other(inv, client):
    """Both belong to one reservation, whose own release sends them in one batch."""
    refused, other = _add_device(inv), _add_device(inv)
    inv.refused = {refused}
    rid = await _insert(ACTIVE, [refused, other])
    await client.delete(f"/{rid}")
    assert (inv.status(refused), inv.status(other)) == ("RESERVED", "RESERVED")
    await sweep()
    assert (inv.status(refused), inv.status(other)) == ("RESERVED", "AVAILABLE")
    assert await _owed() == {(rid, refused)}
    assert (await _debt(rid, refused)).refusals == 1


async def test_refused_devices_delay_another_by_at_most_ceil_s_over_the_tick_bound(inv):
    """45 refused devices owed before one more: it is reached on the third tick, and from
    then on every one has its turn once in three ticks."""
    bad = [_add_device(inv) for _ in range(45)]
    inv.refused = set(bad)
    good = _add_device(inv)
    for device in [*bad, good]:
        await _owe(uuid.uuid4(), device)
    tries = []
    for _ in range(3):
        inv.calls.clear()
        await sweep()
        tries.append(inv.released())
    assert [len(t) for t in tries] == [20, 20, 6 + 15]
    assert inv.status(good) == "AVAILABLE"
    assert sorted(sum(tries, [])[:46]) == sorted(str(d) for d in [*bad, good])
    # The third tick went on with those tried longest ago.
    assert tries[2][6:] == tries[0][:15]


async def test_a_device_with_no_answer_ends_the_tick_and_goes_to_the_back(inv, caplog):
    silent, other = _add_device(inv), _add_device(inv)
    inv.silent = {silent}
    a, b = uuid.uuid4(), uuid.uuid4()
    await _owe(a, silent)
    await _owe(b, other)
    await sweep()
    assert inv.released() == [str(silent)]
    assert (await _debt(a, silent)).refusals == 0
    await sweep()
    assert inv.released() == [str(silent), str(other), str(silent)]
    assert inv.status(other) == "AVAILABLE"


async def test_the_order_is_of_the_tries_and_not_of_the_ticks(inv):
    """A refused device and one inventory never answers for, tried in one tick: the refused
    one, tried earlier, comes first in the next as well, though it was owed later."""
    silent, refused = _add_device(inv), _add_device(inv)
    inv.silent, inv.refused = {silent}, {refused}
    await _owe(uuid.uuid4(), silent)
    await _owe(uuid.uuid4(), refused)
    for _ in range(4):
        await sweep()
    assert inv.released() == [str(silent), *[str(refused), str(silent)] * 3]


async def test_no_try_starts_after_the_ticks_time_is_up(inv, monkeypatch):
    devices = [_add_device(inv) for _ in range(5)]
    for device in devices:
        await _owe(uuid.uuid4(), device)
    clock = iter([0.0, 0.0, 29.9, 30.0])
    monkeypatch.setattr(expiration, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    await sweep()
    assert inv.released() == [str(d) for d in devices[:2]]
    assert len(await _owed()) == 3


async def test_a_try_that_raises_has_gone_to_the_back_of_the_order(inv, monkeypatch):
    first, second = _add_device(inv), _add_device(inv)
    await _owe(uuid.uuid4(), first)
    await _owe(uuid.uuid4(), second)
    real = svc._devices_a_reservation_holds

    async def broken(db, device_ids):
        raise RuntimeError("no database")

    monkeypatch.setattr(svc, "_devices_a_reservation_holds", broken)
    with pytest.raises(RuntimeError, match="no database"):
        await sweep()
    monkeypatch.setattr(svc, "_devices_a_reservation_holds", real)
    await sweep()
    assert inv.released() == [str(second), str(first)]


@pytest.mark.parametrize("stored", [[], ["edge-1"], [None, "old\nname", "new\nname"]])
async def test_a_debt_ends_after_its_last_refusal_and_says_so(inv, monkeypatch, caplog, stored):
    """The line names the device by the newest name any reservation has stored for it, and
    is written without one too. The newest row of all knows another device's name alone."""
    device = _add_device(inv)
    rid = uuid.uuid4()
    await _owe(rid, device)
    async with Session() as s:
        for day, name in enumerate([*stored, None]):
            row = Reservation(
                user_id=OWNER,
                topology_type=TopologyType.PHYSICAL,
                purpose="t",
                start_time=NOW,
                end_time=NOW + HOUR,
                status=ReservationStatus.COMPLETED,
            )
            another = uuid.uuid4()
            names = {another: "another"} | ({device: name} if name else {})
            row.add_devices([device, another], names)
            for member in row.devices:
                member.added_at = NOW + timedelta(days=day)
            s.add(row)
        await s.commit()
    monkeypatch.setattr(owed_release, "MAX_REFUSALS", 3)
    inv.refused = {device}
    with caplog.at_level(logging.ERROR):
        await sweep()
        # Time without an answer counts for nothing.
        inv.down = True
        for _ in range(5):
            await sweep()
        inv.down = False
        await sweep()
        assert (await _debt(rid, device)).refusals == 2
        assert _actions(caplog, "owed_release_given_up") == []
        await sweep()
    assert await _owed() == set()
    [line] = _actions(caplog, "owed_release_given_up")
    assert (line.reservation_id, line.device_id) == (str(rid), str(device))
    names = [name for name in stored if name]
    assert line.device_name == (names[-1] if names else None)
    shown = f'"{names[-1]}"' if names else "no name stored"
    assert f"giving up the release of device {device} ({shown}) after 3 tries" in line.getMessage()
    assert "\n" not in JSONFormatter("reservations").format(line)
    assert "If no reservation has the device" in line.getMessage()
    calls = len(inv.calls)
    await sweep()
    assert len(inv.calls) == calls


def test_a_debt_is_tried_for_a_day_at_the_default_interval():
    interval = type(settings).model_fields["expiration_interval_seconds"].default
    assert owed_release.MAX_REFUSALS * interval == 24 * 3600


async def test_a_debt_owed_anew_starts_its_count_again_and_keeps_its_place(inv):
    device = _add_device(inv)
    rid = uuid.uuid4()
    await _owe(rid, device)
    inv.refused = {device}
    await sweep()
    before = await _debt(rid, device)
    assert (before.refusals, before.tried_at is None) == (1, False)
    await _owe(rid, device)
    after = await _debt(rid, device)
    assert (after.refusals, after.tried_at) == (0, before.tried_at)
    assert after.owed_at > before.owed_at


async def test_a_try_settles_only_the_debt_it_read(inv):
    """The reservation came to owe the device anew while the try read inventory: the later
    debt stays, whether the try would settle the earlier one with a write or without."""
    for exclusive in (True, False):
        device = _add_device(inv, exclusive=exclusive)
        rid = uuid.uuid4()
        await _owe(rid, device)
        async with Session() as s:
            [read] = await owed_release.read(s, rid, [device])
        await _owe(rid, device)
        async with Session() as s:
            assert await owed_release.confirm(s, [read]) == []
            await owed_release.settle(s, [read])
            assert await owed_release.count_refusal(s, read) is None
        assert (await _debt(rid, device)).refusals == 0


async def test_a_release_reads_the_debts_of_its_own_reservation():
    """Two reservations may owe one device; each settles its own."""
    device, mine, another = (uuid.uuid4() for _ in range(3))
    for first, second in ((mine, another), (another, mine)):
        await _owe(first, device)
        await _owe(second, device)
        async with Session() as s:
            [debt] = await owed_release.read(s, mine, [device])
            assert await owed_release.confirm(s, [debt]) == [debt]


async def test_the_sweeps_stamp_is_committed_before_the_try():
    """So it stands whatever the try does, and no lock on the row is held meanwhile."""
    device = uuid.uuid4()
    await _owe(uuid.uuid4(), device)
    async with Session() as s:
        debt = await owed_release.take_next(s, NOW + HOUR)
        assert debt.device_id == device
        assert not s.in_transaction()


async def test_a_device_that_is_owed_no_longer_is_not_written(inv):
    device = _add_device(inv)
    async with Session() as s:
        await svc.release_owed_devices(s, uuid.uuid4(), [device], context_label="t")
    assert inv.calls == []


async def test_with_nothing_owed_the_sweep_asks_nothing(inv):
    inv.down = True
    await sweep()
    assert inv.calls == []


@pytest.mark.parametrize("held", [False, True])
async def test_without_a_token_nothing_is_written_and_nothing_stays_owed(
    inv, client, monkeypatch, held
):
    """HERD then writes no status at all (RES-HOLD-8), so it has none to take back, whether
    another reservation has the device or not."""
    device = _add_device(inv)
    rid = await _insert(ACTIVE, [device])
    if held:
        await _insert(ACTIVE, [device])
    monkeypatch.setattr(settings, "internal_api_token", "")
    assert (await client.delete(f"/{rid}")).status_code == 204
    assert inv.calls == []
    assert await _owed() == set()


# --- beside the rest of the service -------------------------------------------------------


async def test_a_scheduled_activation_lets_releases_end_before_it_reserves(inv, monkeypatch):
    """Its claim takes no device lock, so it waits on the locks before its first write."""
    device = _add_device(inv, status="AVAILABLE")
    await _insert(PENDING, [device])
    steps = []
    real = svc._acquire_device_locks

    async def locks(db, device_ids):
        steps.append(("locks", list(device_ids)))
        await real(db, device_ids)

    async def write():
        steps.append(("write", None))

    monkeypatch.setattr(svc, "_acquire_device_locks", locks)
    inv.on_call = write
    await expiration._run_expiration_cycle()
    assert steps == [("locks", [device]), ("write", None)]


@pytest.mark.parametrize("ending", [_cancel, _early_release, _taken_off_by_an_edit])
async def test_the_request_holds_no_transaction_while_the_release_runs(
    inv, client, ending, monkeypatch
):
    """The release has a session of its own, so the request gives its connection back
    first (RES-POOL-1)."""
    requests = []

    async def sessions():
        async with Session() as session:
            requests.append(session)
            yield session

    app.dependency_overrides[get_db] = sessions
    seen = []
    real = svc.release_owed_devices

    async def release(db, *args, **kwargs):
        seen.append((db is requests[0], requests[0].in_transaction()))
        await real(db, *args, **kwargs)

    monkeypatch.setattr(svc, "release_owed_devices", release)
    await ending(inv, client, _add_device(inv))
    assert seen == [(False, False)]


async def test_the_loop_repeats_what_is_owed_on_its_next_tick(inv, client, monkeypatch):
    """The step through the real loop, whose other steps are faked."""
    from tests._loop_steps import EXPIRATION_STEPS

    device = _add_device(inv)
    await _cancel(inv, client, device)
    inv.down = False

    async def nothing(*args):
        return None

    for name in EXPIRATION_STEPS:
        if name != "_run_owed_release_reconcile":
            monkeypatch.setattr(expiration, name, nothing)

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(expiration.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await expiration.expiration_loop(60)
    assert inv.status(device) == "AVAILABLE"
