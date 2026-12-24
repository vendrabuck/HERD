"""A fork prune never touches a device the reservation holds (RES-FORK-26, issue #2379).

The real PATCH route and the real sweep step run against one stand-in fork
(`_fork_prune_permits.StandInFork`), which carries out a prune at once, loses its answer,
carries it out late, refuses it, or is down. The two locks this rests on are proved on
Postgres in `test_prune_spares_booked_devices_live_pg.py` and cabling's
`test_fork_prune_permit_live_pg.py`; here SQLite takes none.
"""

import asyncio
import itertools
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.services import reservation_service as svc
from app.tasks.expiration import _run_pending_prune_reconcile
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._fork_prune_permits import StandInFork
from tests._harness import override_bearer

SVC = "app.services.reservation_service"
Session = async_sessionmaker(engine, expire_on_commit=False)
OWNER = uuid.uuid4()
A, B, C, INSTANCE = (str(uuid.uuid4()) for _ in range(4))
TEMPLATE = str(uuid.uuid4())
SQL_NULL = "SQL NULL"


@pytest.fixture(autouse=True)
async def _database():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _record(device_id: str) -> dict:
    instance = device_id == INSTANCE
    return {
        "id": device_id,
        "name": f"dev-{device_id[:8]}",
        "status": "AVAILABLE",
        "topology_type": "CLOUD" if instance else "PHYSICAL",
        "template_id": TEMPLATE if instance else str(uuid.uuid4()),
        "exclusive": True,
    }


@pytest.fixture(autouse=True)
def _peers(monkeypatch):
    """Inventory knows every device; the waits between a prune's attempts take no time."""
    monkeypatch.setattr(settings, "internal_api_token", "t")

    async def fetch(ids, *_args, **_kwargs):
        return [_record(str(d)) for d in ids]

    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._fetch_devices_best_effort", new=fetch),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
    ):
        yield


@pytest.fixture
def fork():
    made = StandInFork([A, B, C])
    with patch(f"{SVC}._cabling_fork_call", new=made):
        yield made


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = get_db
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as made:
        yield made
    app.dependency_overrides.clear()


async def _book(*device_ids: str, marker=None, dynamic: bool = False) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    row = Reservation(
        user_id=OWNER,
        device_ids=list(device_ids),
        topology_type=TopologyType.PHYSICAL,
        purpose="t",
        start_time=now - timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status=ReservationStatus.ACTIVE,
        pending_fork_prune_device_ids=marker,
    )
    if dynamic:
        row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.UUID(TEMPLATE))]
    async with Session() as db:
        db.add(row)
        await db.commit()
        return row.id


async def _held(rid: uuid.UUID) -> set[str]:
    async with Session() as db:
        row = (await db.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
        return {str(d) for d in row.device_ids}


async def _owed(rid: uuid.UUID):
    """The marker as stored: SQL_NULL, or its value. A JSON null is not SQL NULL."""
    col = Reservation.pending_fork_prune_device_ids
    async with Session() as db:
        is_null, value = (
            await db.execute(select(col.is_(None), col).where(Reservation.id == rid))
        ).one()
        return SQL_NULL if is_null else value


async def _set_devices(client, rid: uuid.UUID, *device_ids: str, status: int = 200):
    resp = await client.patch(f"/{rid}", json={"device_ids": list(device_ids)})
    assert resp.status_code == status, resp.text
    return resp


# --- The sequences of the issue ------------------------------------------------------


async def test_a_device_added_again_is_never_pruned(client, fork):
    rid = await _book(A, B)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    assert await _owed(rid) == [B]
    fork.asked.clear()

    await _set_devices(client, rid, A, B)
    assert await _owed(rid) == SQL_NULL
    fork.how = "ok"
    await _run_pending_prune_reconcile()

    assert fork.asked == []
    assert fork.drawn == {A, B, C}


async def test_the_other_device_still_owed_is_pruned_and_the_one_added_again_is_not(client, fork):
    rid = await _book(A, B, C)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    assert await _owed(rid) == sorted([B, C])
    fork.asked.clear()

    await _set_devices(client, rid, A, B)
    assert await _owed(rid) == [C]
    fork.how = "ok"
    await _run_pending_prune_reconcile()

    assert fork.asked == [[C]]
    assert fork.drawn == {A, B}
    assert await _owed(rid) == SQL_NULL


async def test_a_second_removal_does_not_prune_a_device_added_back_before_it(client, fork):
    rid = await _book(A, B, C)
    fork.how = "refused"
    await _set_devices(client, rid, A, C)
    await _set_devices(client, rid, A, B, C)
    fork.asked.clear()
    fork.how = "ok"

    await _set_devices(client, rid, A, B)

    assert fork.asked == [[C]]
    assert fork.drawn == {A, B}
    assert await _owed(rid) == SQL_NULL


async def test_one_edit_that_adds_the_owed_device_and_removes_another(client, fork):
    rid = await _book(A, B, C)
    fork.how = "refused"
    await _set_devices(client, rid, A, C)
    fork.asked.clear()

    await _set_devices(client, rid, A, B)

    assert {tuple(named) for named in fork.asked} == {(C,)}
    assert await _owed(rid) == [C]


async def test_a_device_removed_again_after_it_was_added_again_is_pruned(client, fork):
    rid = await _book(A, B)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    await _set_devices(client, rid, A, B)
    await _set_devices(client, rid, A)
    assert await _owed(rid) == [B]
    assert fork.drawn == {A, B, C}

    fork.how = "ok"
    await _run_pending_prune_reconcile()

    assert fork.drawn == {A, C}
    assert await _owed(rid) == SQL_NULL


async def test_a_dynamic_instance_stays_owed_when_another_device_is_added_again(client, fork):
    """An instance its first removal destroyed cannot be added again: inventory no longer
    answers it, the edit is refused, and its prune is still carried out."""
    fork.drawn.add(INSTANCE)
    rid = await _book(A, B, INSTANCE, dynamic=True)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    await _set_devices(client, rid, A, B)
    assert await _owed(rid) == [INSTANCE]

    gone = svc.DevicesNotAnswered([uuid.UUID(INSTANCE)], [_record(A), _record(B)])
    with patch(f"{SVC}._fetch_devices", new=AsyncMock(side_effect=gone)):
        await _set_devices(client, rid, A, B, INSTANCE, status=400)
    assert await _owed(rid) == [INSTANCE]

    fork.how = "ok"
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, B, C}
    assert await _owed(rid) == SQL_NULL


# --- An add that does not stand --------------------------------------------------------


async def test_an_add_that_cannot_void_the_permits_changes_nothing(client, fork):
    """Cabling cannot say that no prune is on its way, so the device is not booked."""
    rid = await _book(A, B)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    fork.how = "down"

    resp = await _set_devices(client, rid, A, B, status=503)

    assert resp.json() == {"detail": "cabling is down"}
    assert await _held(rid) == {A}
    assert await _owed(rid) == [B]
    fork.how = "ok"
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, C}


@pytest.mark.parametrize("body", [{}, {"permit": ""}, {"permit": 5}], ids=str)
async def test_an_add_whose_permit_answer_cannot_be_read_changes_nothing(client, fork, body):
    rid = await _book(A, marker=[B])
    answer = svc.httpx.Response(200, json=body)
    with patch(f"{SVC}._cabling_fork_call", new=AsyncMock(return_value=answer)):
        resp = await _set_devices(client, rid, A, B, status=503)
    assert resp.json() == {"detail": svc.CABLING_PRUNE_PERMIT_ANSWER_UNUSABLE}
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])


# Cabling fails, or is a release that has no permit route yet: its 404 is not "no fork".
PERMIT_ERRORS = [(500, "x"), (404, "Not Found")]


@pytest.mark.parametrize(("status", "detail"), PERMIT_ERRORS, ids=["error", "no_such_route"])
async def test_an_add_that_is_answered_an_error_for_its_permit_changes_nothing(
    client, status, detail
):
    rid = await _book(A, marker=[B])
    answer = svc.httpx.Response(status, json={"detail": detail})
    with patch(f"{SVC}._cabling_fork_call", new=AsyncMock(return_value=answer)):
        resp = await _set_devices(client, rid, A, B, status=503)
    assert resp.json() == {"detail": f"Cabling prune permit returned {status}"}
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])


@pytest.mark.parametrize(("status", "detail"), PERMIT_ERRORS, ids=["error", "no_such_route"])
async def test_a_sweep_that_is_answered_an_error_for_its_permit_prunes_nothing(status, detail):
    rid = await _book(A, marker=[B])
    cabling = AsyncMock(return_value=svc.httpx.Response(status, json={"detail": detail}))
    with patch(f"{SVC}._cabling_fork_call", new=cabling):
        await _run_pending_prune_reconcile()
    asked = [call.args for call in cabling.await_args_list]
    assert asked == [("POST", f"/internal/forks/{rid}/prune-permit")]
    assert await _owed(rid) == [B]


async def test_an_add_that_loses_its_status_guard_leaves_the_prune_owed(client, fork):
    rid = await _book(A, marker=[B])
    with patch(f"{SVC}._claim_status_transition", new=AsyncMock(return_value=False)):
        await _set_devices(client, rid, A, B, status=409)
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, C}


@pytest.mark.parametrize(
    ("status", "detail"),
    [(404, "Fork not found"), (409, "Fork is archived and cannot be edited")],
    ids=["no_fork", "archived"],
)
async def test_an_add_stands_when_cabling_says_there_is_nothing_to_prune(client, status, detail):
    rid = await _book(A, marker=[B])
    answer = svc.httpx.Response(status, json={"detail": detail})
    with patch(f"{SVC}._cabling_fork_call", new=AsyncMock(return_value=answer)):
        await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_an_add_of_a_device_nothing_is_owed_for_asks_cabling_nothing(client, fork):
    fork.how = "down"
    rid = await _book(A, marker=[C])
    await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, [C])


async def test_an_add_waits_for_cabling_no_longer_than_its_bound(client, monkeypatch):
    rid = await _book(A, marker=[B])
    monkeypatch.setattr(svc, "_VOID_PRUNE_PERMITS_TIMEOUT_SECONDS", 0.05)

    async def never_answers(*_args, **_kwargs):
        await asyncio.Event().wait()

    with patch(f"{SVC}._cabling_fork_call", new=never_answers):
        resp = await _set_devices(client, rid, A, B, status=503)
    assert resp.json() == {"detail": "Failed to contact cabling service: TimeoutError"}
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])


async def test_a_removal_takes_a_device_held_all_along_out_of_the_marker_and_asks_nothing(
    client, fork
):
    """As a release before this one could store it. No prune can be on its way for a held
    device, so the removal of another needs nothing of cabling."""
    fork.how = "down"
    rid = await _book(A, B, C, marker=[B])
    await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, [C])


async def test_an_add_leaves_a_marker_that_does_not_name_the_device_as_it_was(client, fork):
    """A corrupt marker included: the sweep heals it, an add has nothing to say of it."""
    rid = await _book(A, marker=["not-a-uuid", C.upper()])
    await _set_devices(client, rid, A, B)
    assert await _owed(rid) == ["not-a-uuid", C.upper()]


# --- The windows between the steps -----------------------------------------------------


async def test_the_add_judges_the_marker_under_its_lock_not_as_first_read(client, fork):
    """Another edit's removal of B is owed only after this edit read the row."""
    rid = await _book(A)
    real = svc._assert_row_as_read

    async def marked_meanwhile(db, *args):
        async with Session() as other:
            await other.execute(
                update(Reservation)
                .where(Reservation.id == rid)
                .values(pending_fork_prune_device_ids=[B])
            )
            await other.commit()
        await real(db, *args)

    with patch(f"{SVC}._assert_row_as_read", new=marked_meanwhile):
        await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_an_add_that_commits_before_the_sweep_judges_the_devices_is_seen(client, fork):
    """The sweep has read the marker and has its permit; then the add commits."""
    rid = await _book(A, marker=sorted([B, C]))
    real = svc._devices_due_a_prune

    async def after_the_add(*args):
        with patch(f"{SVC}._devices_due_a_prune", new=real):
            await _set_devices(client, rid, A, B)
        return await real(*args)

    with patch(f"{SVC}._devices_due_a_prune", new=after_the_add):
        await _run_pending_prune_reconcile()
    # The add took a newer permit, so this tick's prune of C is refused and the next's is not.
    assert (fork.asked, fork.drawn) == ([[C]], {A, B, C})
    assert await _owed(rid) == [C]
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, B}


async def test_an_add_that_commits_while_the_prune_is_on_its_way_voids_it(client, fork):
    rid = await _book(A, marker=[B])

    async def add_b():
        await _set_devices(client, rid, A, B)

    fork.before_a_prune = add_b
    await _run_pending_prune_reconcile()

    assert (fork.asked, fork.refused_as_void) == ([[B]], 1)
    assert fork.drawn == {A, B, C}
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_a_device_removed_again_during_the_prune_that_left_it_out_stays_owed(client, fork):
    """The sweep judged B held and prunes C. B is removed meanwhile, and its own prune does
    not reach cabling: the end of the sweep's prune clears C alone."""
    rid = await _book(A, B, marker=sorted([B, C]))

    async def remove_b():
        fork.how = "down"
        await _set_devices(client, rid, A)
        fork.how = "ok"

    fork.before_a_prune = remove_b
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A, B}, [B])
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL)


async def test_the_sweep_settles_a_marker_that_names_a_held_device(client, fork, caplog):
    """As a release before this one could store it."""
    rid = await _book(A, B, marker=[B])
    with caplog.at_level(logging.INFO, logger=svc.logger.name):
        await _run_pending_prune_reconcile()
    assert (fork.asked, await _owed(rid)) == ([], SQL_NULL)
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "action", "") == "reservation_fork_prune_spared_booked"
    ]
    assert (record.reservation_id, record.device_ids) == (str(rid), [B])


async def test_a_prune_that_cannot_read_what_is_held_is_not_sent(client, fork):
    rid = await _book(A, marker=[B])
    with patch(f"{SVC}._devices_due_a_prune", new=AsyncMock(side_effect=OSError("no database"))):
        await _run_pending_prune_reconcile()
    assert (fork.asked, await _owed(rid)) == ([], [B])


# --- The space ------------------------------------------------------------------------

HOWS = ("ok", "refused", "lost", "late", "down")
LAST_HOWS = ("ok", "late", "down")


@pytest.mark.parametrize("first", ["refused", "lost", "late"])
async def test_no_sequence_of_edits_and_ticks_prunes_a_held_device(client, fork, first):
    """B is removed and its prune fails, then two steps of {B off or on, C off or on, a
    tick}: the first under every fate of a prune, the last under three of them. A late
    prune lands after the step that follows it. After each step no prune took out a device
    that is held, and no held device is still owed one. At the end cabling answers again
    and two ticks settle everything: every device that is off the reservation is out of
    the fork, and no other device is but one that was pruned while it was off."""
    checked = 0
    for steps in itertools.product(
        itertools.product("BC.", HOWS), itertools.product("BC.", LAST_HOWS)
    ):
        fork.__init__([A, B, C])
        rid = await _book(A, B, C)
        for what, how in (("B", first), *steps):
            fork.how = how
            held = await _held(rid)
            taken_before = len(fork.released)
            if what == ".":
                await _run_pending_prune_reconcile()
            else:
                device = {"B": B, "C": C}[what]
                resp = await client.patch(f"/{rid}", json={"device_ids": sorted(held ^ {device})})
                assert resp.status_code in (200, 503), resp.text
            now_held = await _held(rid)
            if how != "late":
                fork.land()
            for released in fork.released[taken_before:]:
                assert not released & now_held, (first, steps, what, how)
            owed = await _owed(rid)
            assert owed == SQL_NULL or not set(owed) & now_held, (first, steps, what, how)
        fork.how = "ok"
        fork.land()
        await _run_pending_prune_reconcile()
        await _run_pending_prune_reconcile()
        held = await _held(rid)
        assert await _owed(rid) == SQL_NULL, (first, steps)
        assert fork.drawn <= held, (first, steps)
        gone_while_off = set().union(*fork.released) if fork.released else set()
        assert fork.drawn == {A, B, C} - gone_while_off, (first, steps)
        async with Session() as db:
            await db.execute(text("DELETE FROM reservation_devices"))
            await db.execute(text("DELETE FROM reservations"))
            await db.commit()
        checked += 1
    assert checked == 135
