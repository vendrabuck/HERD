"""A fork prune never touches a device the reservation holds (RES-FORK-27, issue #2379).

The real PATCH route and the real sweep step run against one stand-in fork
(`_fork_prune_permits.StandInFork`), which carries out a prune at once, loses its answer,
carries it out late, refuses it, or is down. The two locks this rests on are proved on
Postgres in `test_prune_spares_booked_devices_live_pg.py` and cabling's
`test_fork_prune_permit_live_pg.py`; here SQLite takes none.
"""

import asyncio
import contextlib
import contextvars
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
A, B, C, INSTANCE, CLOUD = (str(uuid.uuid4()) for _ in range(5))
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


async def _stamp(rid: uuid.UUID) -> datetime:
    async with Session() as db:
        stmt = select(Reservation.pending_fork_prune_attempted_at).where(Reservation.id == rid)
        return svc.to_utc_instant(await db.scalar(stmt))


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


async def test_a_dynamic_instance_added_again_is_not_in_conflict_with_its_own_reservation(
    client, fork
):
    """An instance can come back until it is destroyed. Inventory names the dynamic request
    it was made for, and that request is this reservation's own (RES-CONFLICT-9), so the
    claim for an added device leaves the reservation itself out."""
    rid = await _book(INSTANCE, CLOUD, dynamic=True)
    async with Session() as db:
        request = await db.scalar(
            select(ReservationDynamicRequest.id).where(
                ReservationDynamicRequest.reservation_id == rid
            )
        )

    async def fetch(ids, *_args, **_kwargs):
        records = [_record(str(d)) for d in ids]
        for record in records:
            record["topology_type"] = "CLOUD"
            if record["id"] == INSTANCE:
                record["request_id"] = str(request)
        return records

    fork.how = "refused"
    with patch(f"{SVC}._fetch_devices", new=fetch):
        await _set_devices(client, rid, CLOUD)
        assert await _owed(rid) == [INSTANCE]
        await _set_devices(client, rid, CLOUD, INSTANCE)
    assert (await _held(rid), await _owed(rid)) == ({CLOUD, INSTANCE}, SQL_NULL)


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
    assert svc._VOID_PRUNE_PERMITS_TIMEOUT_SECONDS == 5.0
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
    """Another edit's removal of B is owed only after this edit read the row. An attempt at
    it began since, too, on a host whose clock is ahead: this edit's stamp is later still."""
    rid = await _book(A)
    theirs = datetime.now(timezone.utc) + timedelta(days=1)
    real = svc._assert_row_as_read

    async def marked_meanwhile(db, *args):
        async with Session() as other:
            await other.execute(
                update(Reservation)
                .where(Reservation.id == rid)
                .values(pending_fork_prune_device_ids=[B], pending_fork_prune_attempted_at=theirs)
            )
            await other.commit()
        await real(db, *args)

    with patch(f"{SVC}._assert_row_as_read", new=marked_meanwhile):
        await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)
    assert await _stamp(rid) == theirs + timedelta(microseconds=1)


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
    # The add voided this tick's permit, so C waits for the next tick too.
    assert (fork.asked, fork.refused_as_void, fork.drawn) == ([[C]], 1, {A, B, C})
    assert await _owed(rid) == [C]
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, B}


@pytest.mark.parametrize("stored", [B, B.upper()], ids=["canonical", "spelled"])
async def test_an_add_that_commits_while_the_prune_is_on_its_way_voids_it(client, fork, stored):
    rid = await _book(A, marker=[stored])

    async def add_b():
        await _set_devices(client, rid, A, B)

    fork.before_a_prune = add_b
    await _run_pending_prune_reconcile()

    assert (fork.asked, fork.refused_as_void) == ([[B]], 1)
    assert fork.drawn == {A, B, C}
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_a_swap_that_adds_the_owed_device_voids_the_prune_on_its_way(client, fork):
    """One edit adds B back and takes C off. Its own prune, which would ask for a permit
    too, comes only after its commit, so it is held back here."""
    rid = await _book(A, C, marker=[B])

    async def swap():
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A, B)

    fork.before_a_prune = swap
    await _run_pending_prune_reconcile()

    assert (fork.asked[0], fork.refused_as_void) == ([B], 1)
    assert B in fork.drawn
    assert (await _held(rid), await _owed(rid)) == ({A, B}, [C])


async def test_a_device_removed_again_during_the_prune_that_left_it_out_stays_owed(client, fork):
    """The sweep judged B held and prunes C. B is removed meanwhile, and its own prune does
    not reach cabling. That attempt began later, so the end of the sweep's prune clears
    nothing, and the next tick settles both."""
    rid = await _book(A, B, marker=sorted([B, C]))

    async def remove_b():
        fork.how = "down"
        await _set_devices(client, rid, A)
        fork.how = "ok"

    fork.before_a_prune = remove_b
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A, B}, sorted([B, C]))
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL)


async def test_a_debt_another_attempt_settled_is_not_pruned_again(client, fork):
    """This sweep has read the marker, another attempt settles it, and a tab that still
    draws B stores its draft. An edit that adds B then finds nothing owed and voids
    nothing, so no prune that names B may be on its way."""
    rid = await _book(A, marker=[B])
    real = svc._prune_removed_devices_from_fork_best_effort

    async def add_b():
        await _set_devices(client, rid, A, B)

    async def after_another_attempt(*args, **kwargs):
        await real(*args, attempts=1)
        assert await _owed(rid) == SQL_NULL
        fork.draw(B)
        fork.before_a_prune = add_b
        await real(*args, **kwargs)

    with patch(
        "app.tasks.expiration._prune_removed_devices_from_fork_best_effort",
        new=after_another_attempt,
    ):
        await _run_pending_prune_reconcile()
    assert fork.asked == [[B]]
    assert fork.drawn == {A, B, C}


async def test_a_settled_device_is_left_out_of_an_attempt_at_what_is_still_owed(client, fork):
    """As above, and the marker this sweep read names C too, whose debt stands. So there is
    an attempt, and it must not name B: the edit that adds B during it voids nothing."""
    rid = await _book(A, marker=sorted([B, C]))
    real = svc._prune_removed_devices_from_fork_best_effort

    async def add_b():
        await _set_devices(client, rid, A, B)

    async def after_b_was_settled(*args, **kwargs):
        async with Session() as db:
            row = (await db.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
            row.pending_fork_prune_device_ids = [C]
            await db.commit()
        fork.before_a_prune = add_b
        await real(*args, **kwargs)

    with patch(
        "app.tasks.expiration._prune_removed_devices_from_fork_best_effort",
        new=after_b_was_settled,
    ):
        await _run_pending_prune_reconcile()
    assert fork.asked == [[C]]
    assert (await _held(rid), fork.drawn, await _owed(rid)) == ({A, B}, {A, B}, SQL_NULL)


async def test_a_settled_device_is_not_cleared_when_there_was_no_fork_yet(client, fork):
    """As above, and cabling has no fork, so this attempt judges nothing and clears what it
    began with. That is C alone: B is added, wired, and removed again before the clear, and
    is owed a prune that has not begun."""
    rid = await _book(A, marker=[C])
    fork.how = "no_fork"
    real = svc._clear_pending_fork_prune

    async def after_the_edits(*args):
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A, B)
            await _set_devices(client, rid, A)
        await real(*args)

    named = [uuid.UUID(B), uuid.UUID(C)]
    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_edits):
        await svc._prune_removed_devices_from_fork_best_effort(rid, named, attempts=1)
    assert await _owed(rid) == [B]


@pytest.mark.parametrize("fork_holds_c", [True, False])
async def test_a_device_removed_again_after_it_was_judged_held_stays_owed(
    client, fork, fork_holds_c
):
    """B is owed when the attempt begins, added again before it judges, and removed again
    while its prune of C is on its way. The end of that prune clears C alone, whether or
    not the prune released anything."""
    if not fork_holds_c:
        fork.drawn.discard(C)
    rid = await _book(A, marker=sorted([B, C]))
    attempt = svc._prune_removed_devices_from_fork_best_effort
    real = svc._ask_fork_prune_permit

    async def after_b_was_added(*args):
        with patch(f"{SVC}._ask_fork_prune_permit", new=real):
            await _set_devices(client, rid, A, B)
        return await real(*args)

    async def remove_b():
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A)

    fork.before_a_prune = remove_b
    with patch(f"{SVC}._ask_fork_prune_permit", new=after_b_was_added):
        await attempt(rid, [uuid.UUID(B), uuid.UUID(C)], attempts=1)
    assert (fork.asked, fork.drawn, await _owed(rid)) == ([[C]], {A, B}, [B])


async def test_a_removal_that_finds_no_fork_settles_all_that_is_owed(client, fork):
    """No topology, so no fork can appear that holds B or C."""
    rid = await _book(A, B, marker=[C])
    fork.how = "no_fork"
    await _set_devices(client, rid, A)
    assert await _owed(rid) == SQL_NULL


async def test_there_is_no_attempt_when_nothing_is_owed(client, fork):
    """B was removed and settled, and an attempt that had read it comes after: nothing is
    asked or written."""
    rid = await _book(A, B)
    await _set_devices(client, rid, A)
    assert await _owed(rid) == SQL_NULL
    before = await _stamp(rid)
    with patch(f"{SVC}._ask_fork_prune_permit", new=AsyncMock()) as ask:
        await svc._prune_removed_devices_from_fork_best_effort(rid, [uuid.UUID(B)], attempts=1)
    assert (ask.await_count, await _owed(rid), await _stamp(rid)) == (0, SQL_NULL, before)


@pytest.fixture(params=["runs", "stands_still", "goes_back"])
def clock(request, monkeypatch):
    """Two attempts within one tick of the clock, or after it was set back, are two
    attempts all the same."""
    if request.param == "runs":
        return
    began, step = datetime.now(timezone.utc), itertools.count()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            back = next(step) if request.param == "goes_back" else 0
            return began.astimezone(tz) - timedelta(seconds=back)

    monkeypatch.setattr(svc, "datetime", Clock)


@pytest.mark.parametrize(
    "stored_ahead", [None, timedelta(days=-1), timedelta(0), timedelta(days=1)], ids=str
)
@pytest.mark.parametrize("aware", [True, False])
def test_a_stamp_is_later_than_the_stored_one_whatever_the_clock_says(stored_ahead, aware):
    before = datetime.now(timezone.utc)
    stored = None if stored_ahead is None else before + stored_ahead
    given = stored if aware or stored is None else stored.replace(tzinfo=None)
    stamp = svc._next_prune_stamp(given)
    assert stamp >= before
    assert stored is None or stamp > stored
    if stored_ahead == timedelta(days=1):
        assert stamp == stored + timedelta(microseconds=1)
    else:
        assert stamp <= datetime.now(timezone.utc) + timedelta(microseconds=1)


@pytest.mark.usefixtures("clock")
async def test_an_end_of_a_prune_that_a_newer_one_outran_clears_nothing(client, fork):
    """B is pruned; before that attempt clears it, B is added, wired, and removed again. The
    clear leaves the new debt, so an add during the second prune voids that prune."""
    rid = await _book(A, B)
    real = svc._clear_pending_fork_prune

    async def after_the_edits(*args):
        with patch(f"{SVC}._clear_pending_fork_prune", new=real):
            await _set_devices(client, rid, A, B)
            fork.draw(B)

            async def the_first_clears_then_b_is_added():
                await real(*args)
                assert await _owed(rid) == [B]
                await _set_devices(client, rid, A, B)

            fork.before_a_prune = the_first_clears_then_b_is_added
            await _set_devices(client, rid, A)

    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_edits):
        await _set_devices(client, rid, A)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)
    assert fork.drawn == {A, B, C}


@pytest.mark.parametrize("second", ["refused", "down"])
async def test_a_device_removed_again_before_its_first_prune_ended_stays_owed(client, fork, second):
    """Also when the second prune was given no permit, and so judged nothing."""
    rid = await _book(A, B)
    real = svc._clear_pending_fork_prune

    async def after_the_edits(*args):
        await _set_devices(client, rid, A, B)
        fork.draw(B)
        fork.how = second
        await _set_devices(client, rid, A)
        fork.how = "ok"
        await real(*args)

    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_edits):
        await _set_devices(client, rid, A)
    assert (fork.drawn, await _owed(rid)) == ({A, B, C}, [B])
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)


@pytest.mark.parametrize("second", ["refused", "down"])
async def test_a_device_removed_again_after_there_was_no_fork_yet_stays_owed(client, fork, second):
    """Cabling had no fork for B's first prune. Before that attempt clears B, B is added,
    the fork is made and B wired in it, and B is removed again."""
    rid = await _book(A, B)
    real = svc._clear_pending_fork_prune

    async def after_the_edits(*args):
        await _set_devices(client, rid, A, B)
        fork.how = second
        await _set_devices(client, rid, A)
        fork.how = "ok"
        await real(*args)

    fork.how = "no_fork"
    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_edits):
        await _set_devices(client, rid, A)
    assert (fork.drawn, await _owed(rid)) == ({A, B, C}, [B])
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)


async def test_a_held_device_an_old_marker_names_is_owed_its_prune_once_removed(client, fork):
    """A release before this one could store B in the marker while B is held. The sweep finds
    no fork; before it clears B, the fork is made and B is removed, and nothing prunes it."""
    rid = await _book(A, B, marker=[B])
    real = svc._clear_pending_fork_prune

    async def after_the_removal(*args):
        fork.how = "down"
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A)
        await real(*args)

    fork.how = "no_fork"
    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_removal):
        await _run_pending_prune_reconcile()
    assert await _owed(rid) == [B]


async def test_an_attempt_sends_no_prune_for_what_a_newer_one_settled(client, fork, caplog):
    """The second begins, and settles B, between the first one's permit and its judgment."""
    rid = await _book(A, marker=[B])
    real = svc._devices_due_a_prune

    async def after_another_sweep(*args):
        with patch(f"{SVC}._devices_due_a_prune", new=real):
            await _run_pending_prune_reconcile()
        return await real(*args)

    with patch(f"{SVC}._devices_due_a_prune", new=after_another_sweep):
        await _run_pending_prune_reconcile()
    assert (fork.asked, fork.refused_as_void) == ([[B]], 0)
    assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_removal_that_a_sweep_outran_finds_its_device_settled(client, fork):
    rid = await _book(A, B)
    real = svc._ask_fork_prune_permit

    async def after_a_sweep(*args):
        with patch(f"{SVC}._ask_fork_prune_permit", new=real):
            await _run_pending_prune_reconcile()
        return await real(*args)

    with patch(f"{SVC}._ask_fork_prune_permit", new=after_a_sweep):
        await _set_devices(client, rid, A)
    assert (fork.asked, fork.drawn, await _owed(rid)) == ([[B]], {A, C}, SQL_NULL)


@contextlib.asynccontextmanager
async def _two_attempts(rid, fork):
    """Two attempts at one reservation, as two instances make them. Gives `step(n)`, which
    lets attempt n take its next step to the end: it begins, gets its permit, judges the
    devices, its prune arrives, its end is stored. Past its last step it does nothing. What
    is left at the end is done then, attempt 0 first."""
    mine = contextvars.ContextVar("mine", default=None)
    waits, turns = ([asyncio.Event(), asyncio.Event()] for _ in range(2))

    def in_turn(real):
        async def step(*args, **kwargs):
            n = mine.get()
            if n is not None:
                waits[n].set()
                await turns[n].wait()
                turns[n].clear()
            return await real(*args, **kwargs)

        return step

    prune = in_turn(fork)

    async def cabling(method, path, **kwargs):
        return await (prune if path.endswith("/prune-devices") else fork)(method, path, **kwargs)

    async def attempt(n):
        mine.set(n)
        await svc._prune_removed_devices_from_fork_best_effort(rid, [uuid.UUID(B)], attempts=1)

    async def step(n):
        for last in (False, True):
            waiting = asyncio.create_task(waits[n].wait())
            await asyncio.wait({tasks[n], waiting}, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
            if tasks[n].done() or last:
                return
            waits[n].clear()
            turns[n].set()

    names = ("_begin_prune_attempt", "_ask_fork_prune_permit", "_devices_due_a_prune")
    with contextlib.ExitStack() as patches:
        for name in (*names, "_clear_pending_fork_prune"):
            patches.enter_context(patch(f"{SVC}.{name}", new=in_turn(getattr(svc, name))))
        patches.enter_context(patch(f"{SVC}._cabling_fork_call", new=cabling))
        tasks = [asyncio.create_task(attempt(n)) for n in (0, 1)]
        try:
            yield step
            for n in (0, 1):
                while not tasks[n].done():
                    await step(n)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_of_two_attempts_one_is_carried_out_in_whatever_order_their_steps_come(client, fork):
    """So a second reservations instance adds no tick to the wait for a release. When the
    other attempt's stamp is the newer one the marker keeps the device, and the next attempt
    settles it with a prune that changes nothing."""
    kept = 0
    for first in itertools.combinations(range(10), 5):
        fork.__init__([A, B])
        rid = await _book(A, marker=[B])
        async with _two_attempts(rid, fork) as step:
            for place in range(10):
                await step(0 if place in first else 1)
        assert (fork.drawn, fork.released) == ({A}, [{B}]), first
        kept += await _owed(rid) != SQL_NULL
        await _run_pending_prune_reconcile()
        assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL), first
    assert 0 < kept < 252


async def test_an_attempt_that_goes_on_clears_what_it_settled(client, fork):
    """The second began later and is slow. The first takes a new stamp as it judges, and its
    end holds that one, so the marker is empty without another tick."""
    rid = await _book(A, marker=[B])
    async with _two_attempts(rid, fork) as step:
        for n in (0, 1, 0, 0, 0, 0):
            await step(n)
        assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)
    assert (fork.asked, fork.refused_as_void) == ([[B]], 0)


@pytest.mark.usefixtures("clock")
async def test_an_attempt_that_goes_on_keeps_the_newer_one_from_clearing(client, fork):
    """The second began later, and its prune is carried out. A tab that still draws B stores
    its draft, and the first gets its permit and judges B due. The second's end must leave B
    in the marker, or an edit that adds B now would not void the first one's prune."""
    rid = await _book(A, marker=[B])
    async with _two_attempts(rid, fork) as step:
        for n in (0, 1, 1, 1, 1):
            await step(n)
        assert fork.drawn == {A, C}
        fork.draw(B)
        await step(0)
        seconds = await _stamp(rid)
        await step(0)
        assert await _stamp(rid) > seconds
        await step(1)
        assert await _owed(rid) == [B]
        await _set_devices(client, rid, A, B)
    assert (fork.asked, fork.refused_as_void) == ([[B], [B]], 1)
    assert (await _held(rid), fork.drawn, await _owed(rid)) == ({A, B}, {A, B, C}, SQL_NULL)


@pytest.mark.usefixtures("clock")
async def test_of_two_attempts_under_way_only_the_last_to_begin_clears(client, fork):
    """No edit between them: the first one's end must not clear what the second, whose
    prune is on its way, still names."""
    rid = await _book(A, marker=[B])
    real = svc._clear_pending_fork_prune
    ends = []

    async def add_b():
        await _set_devices(client, rid, A, B)

    async def the_first_ends_late(*args):
        ends.append(args)
        if len(ends) > 1:
            return await real(*args)
        fork.draw(B)

        async def the_first_clears_then_b_is_added():
            await real(*args)
            await add_b()

        fork.before_a_prune = the_first_clears_then_b_is_added
        await _run_pending_prune_reconcile()

    with patch(f"{SVC}._clear_pending_fork_prune", new=the_first_ends_late):
        await _run_pending_prune_reconcile()
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)
    assert (fork.refused_as_void, fork.drawn) == (1, {A, B, C})


@pytest.fixture
async def full_batch(fork):
    """Twenty other reservations whose prune keeps failing, so every tick has a full batch
    without the test's own. `taken` counts the calls the stand-in fork gets."""
    others = {str(await _book(str(uuid.uuid4()), marker=[str(uuid.uuid4())])) for _ in range(20)}
    taken = []

    async def cabling(method, path, json_body=None, **_kwargs):
        if path.split("/")[3] in others:
            raise OSError("this fork cannot be pruned")
        taken.append(path)
        return await fork(method, path, json_body=json_body)

    with patch(f"{SVC}._cabling_fork_call", new=cabling):
        yield taken


async def test_a_removal_settles_all_that_is_owed_so_no_stream_of_edits_can_hold_it_back(
    client, fork, full_batch
):
    """Each edit's own attempt sends its row to the back of the rotation, so an edit before
    every tick would keep the sweep from C for good if the attempt left C out."""
    rid = await _book(A, B, marker=[C])
    # The first edit's own prune fails, as C's did before it.
    fork.how = "refused"
    await _set_devices(client, rid, A)
    assert (fork.drawn, await _owed(rid)) == ({A, B, C}, sorted([B, C]))
    full_batch.clear()
    await _run_pending_prune_reconcile()
    assert full_batch == [], "the sweep took the row: the batch was not full"
    fork.how = "ok"
    fork.asked.clear()
    new = str(uuid.uuid4())
    await _set_devices(client, rid, A, new)
    await _set_devices(client, rid, A)
    assert fork.asked == [sorted([B, C, new])]
    assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL)


async def test_a_removal_overtaken_by_an_add_tries_what_else_is_owed(client, fork, full_batch):
    """Another client adds B back after its removal committed and before the removal's
    attempt begins. Both edits sent the row to the back of the rotation, so if that attempt
    ended because B is owed no more, such a pair before every tick would hold C back for
    good."""
    rid = await _book(A, B, marker=[C])
    real = svc._begin_prune_attempt

    async def after_b_was_added(*args):
        with patch(f"{SVC}._begin_prune_attempt", new=real):
            await _set_devices(client, rid, A, B)
        return await real(*args)

    with patch(f"{SVC}._begin_prune_attempt", new=after_b_was_added):
        await _set_devices(client, rid, A)
    assert (fork.asked, fork.drawn) == ([[C]], {A, B})
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_adding_owed_devices_back_holds_the_rest_no_longer_than_there_are_some(
    client, fork, full_batch
):
    """Each add sends the row to the back and tries nothing, and costs the most just before
    the tick that would take the row. Two devices added back, 21 marked rows: C waits
    2 + 2 * (2 - 1) ticks, the bound of RES-FORK-17, and no more."""
    other = str(uuid.uuid4())
    fork.draw(other)
    rid = await _book(A, B, other, C)
    fork.how = "refused"
    await _set_devices(client, rid, A)
    fork.how = "ok"
    held, taken_by = [A], []
    for back in (None, B, other, None):
        if back is not None:
            held.append(back)
            await _set_devices(client, rid, *held)
        full_batch.clear()
        await _run_pending_prune_reconcile()
        taken_by.append(bool(full_batch))
    assert taken_by == [False, False, False, True]
    assert (fork.drawn, await _owed(rid)) == ({A, B, other}, SQL_NULL)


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


async def test_a_device_another_reservation_holds_is_still_pruned_from_this_one(client, fork):
    """What counts is what THIS reservation holds, and only its own marker is written."""
    other = await _book(B, C, marker=[A])
    rid = await _book(A, B, marker=sorted([B, C]))
    named = [uuid.UUID(B), uuid.UUID(C)]
    await svc._prune_removed_devices_from_fork_best_effort(rid, named, attempts=1)
    assert (fork.asked, fork.drawn) == ([[C]], {A, B})
    assert (await _owed(rid), await _owed(other)) == (SQL_NULL, [A])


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
