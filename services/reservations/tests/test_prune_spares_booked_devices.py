"""A fork prune never touches a device the reservation holds (RES-FORK-27, issue #2379).

The real PATCH route and the real sweep step run against one stand-in fork
(`_fork_stand_in.StandInFork`), which carries out a prune at once, loses its answer,
carries it out late, refuses it, or is down. The two locks this rests on are proved on
Postgres in `test_prune_spares_booked_devices_live_pg.py` and cabling's
`test_fork_device_set_live_pg.py`; here SQLite takes none.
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
from app.services import fork_device_set
from app.services import reservation_service as svc
from app.tasks.expiration import _run_pending_prune_reconcile
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._fork_stand_in import StandInFork
from tests._harness import override_bearer

pytestmark = pytest.mark.usefixtures("edits_tell_cabling")

SVC = "app.services.reservation_service"
READS_THE_SET = "app.services.fork_device_set.device_set_to_send"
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


async def _stamp(rid: uuid.UUID) -> datetime | None:
    async with Session() as db:
        stmt = select(Reservation.pending_fork_prune_attempted_at).where(Reservation.id == rid)
        return await db.scalar(stmt)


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


# --- An edit that does not stand -------------------------------------------------------

# Each edit of a reservation that holds A and C and whose prune of B is owed.
EDITS = {"adds": [A, B, C], "removes": [A], "swaps": [A, B]}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS.keys())
@pytest.mark.parametrize(
    ("how", "detail"), [("down", "cabling is down"), ("told_lost", "the answer was lost")]
)
async def test_an_edit_cabling_does_not_answer_changes_nothing(client, fork, how, detail, edit):
    rid = await _book(A, C, marker=[B])
    fork.how = how

    resp = await _set_devices(client, rid, *edit, status=503)

    assert resp.json() == {"detail": detail}
    assert (await _held(rid), await _owed(rid), fork.asked) == ({A, C}, [B], [])
    # Nor does it stand in the way of what comes next.
    fork.how = "ok"
    await _run_pending_prune_reconcile()
    assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)
    await _set_devices(client, rid, *edit)
    assert await _held(rid) == set(edit)


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS.keys())
@pytest.mark.parametrize("status", [500, 404, 200, 409])
async def test_an_edit_cabling_answers_anything_else_changes_nothing(client, status, edit):
    """The 404 is that of a cabling that has no such route yet."""
    rid = await _book(A, C, marker=[B])
    cabling = AsyncMock(return_value=svc.httpx.Response(status, json={"detail": "Not Found"}))
    with patch(f"{SVC}._cabling_fork_call", new=cabling):
        resp = await _set_devices(client, rid, *edit, status=503)
    assert resp.json() == {"detail": f"Cabling device set returned {status}"}
    assert [call.args for call in cabling.await_args_list] == [
        ("PUT", f"/internal/forks/{rid}/device-set")
    ]
    assert (await _held(rid), await _owed(rid)) == ({A, C}, [B])


async def test_an_add_that_loses_its_status_guard_leaves_the_prune_owed(client, fork):
    rid = await _book(A, marker=[B])
    with patch(f"{SVC}._claim_status_transition", new=AsyncMock(return_value=False)):
        await _set_devices(client, rid, A, B, status=409)
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])
    await _run_pending_prune_reconcile()
    assert fork.drawn == {A, C}


async def test_an_edit_stands_when_there_is_no_fork_yet(client, fork):
    rid = await _book(A, marker=[B])
    fork.how = "no_fork"
    await _set_devices(client, rid, A, B)
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_an_edit_waits_for_cabling_no_longer_than_its_bound(client, monkeypatch):
    rid = await _book(A, marker=[B])
    assert svc._TELL_DEVICE_SET_TIMEOUT_SECONDS == 5.0
    monkeypatch.setattr(svc, "_TELL_DEVICE_SET_TIMEOUT_SECONDS", 0.05)

    async def never_answers(*_args, **_kwargs):
        await asyncio.Event().wait()

    with patch(f"{SVC}._cabling_fork_call", new=never_answers):
        resp = await _set_devices(client, rid, A, B, status=503)
    assert resp.json() == {"detail": "Failed to contact cabling service: TimeoutError"}
    assert (await _held(rid), await _owed(rid)) == ({A}, [B])


async def test_a_removal_takes_a_device_held_all_along_out_of_the_marker(client, fork):
    """As a release before this one could store it."""
    fork.how = "refused"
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


async def test_an_add_that_commits_before_the_sweep_reads_the_marker_is_seen(client, fork):
    """The sweep has read the devices the reservation holds; then the add commits. Its prune
    of C is refused for its number, and sent again for the devices held now."""
    rid = await _book(A, marker=sorted([B, C]))
    real = svc._devices_marked_for_a_prune

    async def after_the_add(*args):
        with patch(f"{SVC}._devices_marked_for_a_prune", new=real):
            if B not in await _held(rid):
                await _set_devices(client, rid, A, B)
        return await real(*args)

    with patch(f"{SVC}._devices_marked_for_a_prune", new=after_the_add):
        await _run_pending_prune_reconcile()
    assert (fork.asked, fork.refused_as_older) == ([[C], [C]], 1)
    assert (fork.drawn, await _owed(rid)) == ({A, B}, SQL_NULL)


@pytest.mark.parametrize("stored", [B, B.upper()], ids=["canonical", "spelled"])
async def test_an_add_that_commits_while_the_prune_is_on_its_way_outruns_it(client, fork, stored):
    rid = await _book(A, marker=[stored])

    async def add_b():
        await _set_devices(client, rid, A, B)

    fork.before_a_prune = add_b
    await _run_pending_prune_reconcile()

    assert (fork.asked, fork.refused_as_older) == ([[B]], 1)
    assert fork.drawn == {A, B, C}
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_a_swap_that_adds_the_owed_device_outruns_the_prune_on_its_way(client, fork):
    """One edit adds B back and takes C off. Its own prune comes only after its commit, so
    it is held back here, and the sweep's settles C once it is sent again."""
    rid = await _book(A, C, marker=[B])

    async def swap():
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A, B)

    fork.before_a_prune = swap
    await _run_pending_prune_reconcile()

    assert (fork.asked, fork.refused_as_older) == ([[B], [C]], 1)
    assert fork.drawn == {A, B}
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


async def test_a_device_removed_again_during_the_prune_that_left_it_out_is_settled(client, fork):
    """The sweep judged B held and prunes C. B is removed meanwhile, and its own prune is
    refused. The sweep's is sent again for the devices held now, and settles both."""
    rid = await _book(A, B, marker=sorted([B, C]))

    async def remove_b():
        fork.how = "refused"
        await _set_devices(client, rid, A)
        fork.how = "ok"

    fork.before_a_prune = remove_b
    await _run_pending_prune_reconcile()
    assert (fork.asked[0], fork.asked[-1], fork.refused_as_older) == ([C], sorted([B, C]), 1)
    assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL)


async def test_a_debt_another_attempt_settled_is_not_pruned_again(client, fork):
    """This sweep has read the marker, another attempt settles it, and a tab that still
    draws B stores its draft. Nothing is owed any more, so nothing is asked."""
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
    an attempt, at C alone, and again for the devices held once B is added during it."""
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
    assert fork.asked == [[C], [C]]
    assert (await _held(rid), fork.drawn, await _owed(rid)) == ({A, B}, {A, B}, SQL_NULL)


async def test_a_settled_device_is_not_cleared_when_there_was_no_fork_yet(client, fork):
    """As above, and cabling has no fork. B is added, wired, and removed again before the
    attempt's end, and is owed a prune that has not begun, so that end clears nothing."""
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
    assert await _owed(rid) == sorted([B, C])


@pytest.mark.parametrize("fork_holds_c", [True, False])
async def test_a_device_removed_again_after_it_was_judged_held_is_settled(
    client, fork, fork_holds_c
):
    """B is owed when the attempt begins, added again before it reads the marker, and removed
    again while its prune of C is on its way. The prune goes out again for both, whether or
    not the fork holds C."""
    if not fork_holds_c:
        fork.drawn.discard(C)
    rid = await _book(A, marker=sorted([B, C]))
    real = svc._devices_marked_for_a_prune
    reads = []

    async def after_b_was_added(*args):
        reads.append(args)
        if len(reads) == 1:
            await _set_devices(client, rid, A, B)
        return await real(*args)

    async def remove_b():
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A)

    attempt = svc._prune_removed_devices_from_fork_best_effort
    fork.before_a_prune = remove_b
    with patch(f"{SVC}._devices_marked_for_a_prune", new=after_b_was_added):
        await attempt(rid, [uuid.UUID(B), uuid.UUID(C)], attempts=1)
    assert (fork.asked, fork.drawn) == ([[C], sorted([B, C])], {A})
    assert await _owed(rid) == SQL_NULL


async def test_a_removal_that_finds_no_fork_settles_all_that_is_owed(client, fork):
    """No topology, so no fork can appear that holds B or C."""
    rid = await _book(A, B, marker=[C])
    fork.how = "no_fork"
    await _set_devices(client, rid, A)
    assert await _owed(rid) == SQL_NULL


async def test_there_is_no_attempt_when_nothing_is_owed(client, fork):
    """B was removed and settled, and an attempt that had read it comes after: nothing is
    asked."""
    rid = await _book(A, B)
    await _set_devices(client, rid, A)
    assert (await _owed(rid), fork.asked) == (SQL_NULL, [[B]])
    await svc._prune_removed_devices_from_fork_best_effort(rid, [uuid.UUID(B)], attempts=1)
    assert (fork.asked, await _owed(rid)) == ([[B]], SQL_NULL)


async def test_an_end_of_a_prune_that_a_newer_one_outran_clears_nothing(client, fork):
    """B is pruned; before that attempt clears it, B is added, wired, and removed again. The
    clear leaves the new debt, and an add during the second prune outruns that prune."""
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


@pytest.mark.parametrize("second", ["refused", "late"])
async def test_a_device_removed_again_before_its_first_prune_ended_stays_owed(client, fork, second):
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


@pytest.mark.parametrize("second", ["refused", "late"])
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
        with patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()):
            await _set_devices(client, rid, A)
        await real(*args)

    fork.how = "no_fork"
    with patch(f"{SVC}._clear_pending_fork_prune", new=after_the_removal):
        await _run_pending_prune_reconcile()
    assert await _owed(rid) == [B]


async def test_an_attempt_sends_no_prune_for_what_another_settled(client, fork, caplog):
    """The second begins, and settles B, after the first one read what is held."""
    rid = await _book(A, marker=[B])
    real = svc._devices_marked_for_a_prune

    async def after_another_sweep(*args):
        with patch(f"{SVC}._devices_marked_for_a_prune", new=real):
            await _run_pending_prune_reconcile()
        return await real(*args)

    with patch(f"{SVC}._devices_marked_for_a_prune", new=after_another_sweep):
        await _run_pending_prune_reconcile()
    assert (fork.asked, fork.refused_as_older) == ([[B]], 0)
    assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_removal_that_a_sweep_outran_finds_its_device_settled(client, fork):
    rid = await _book(A, B)
    real = svc._devices_marked_for_a_prune

    async def after_a_sweep(*args):
        with patch(f"{SVC}._devices_marked_for_a_prune", new=real):
            await _run_pending_prune_reconcile()
        return await real(*args)

    with patch(f"{SVC}._devices_marked_for_a_prune", new=after_a_sweep):
        await _set_devices(client, rid, A)
    assert (fork.asked, fork.drawn, await _owed(rid)) == ([[B]], {A, C}, SQL_NULL)


@contextlib.asynccontextmanager
async def _two_attempts(rid, fork):
    """Two attempts at one reservation, as two instances make them. Gives `step(n)`, which
    lets attempt n take its next step to the end: it reads what is held, it reads the
    marker, its prune arrives, its end is stored. Past its last step it does nothing. What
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

    with contextlib.ExitStack() as patches:
        for name in ("_devices_marked_for_a_prune", "_clear_pending_fork_prune"):
            patches.enter_context(patch(f"{SVC}.{name}", new=in_turn(getattr(svc, name))))
        read = in_turn(fork_device_set.device_set_to_send)
        patches.enter_context(patch(READS_THE_SET, new=read))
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


async def test_two_attempts_settle_one_debt_in_whatever_order_their_steps_come(client, fork):
    """So a second reservations instance adds no tick to the wait for a release."""
    orders = list(itertools.combinations(range(8), 4))
    for first in orders:
        fork.__init__([A, B])
        rid = await _book(A, marker=[B])
        async with _two_attempts(rid, fork) as step:
            for place in range(8):
                await step(0 if place in first else 1)
        assert (fork.drawn, fork.released, fork.refused_as_older) == ({A}, [{B}], 0), first
        assert await _owed(rid) == SQL_NULL, first
    assert len(orders) == 70


async def test_a_prune_on_its_way_is_outrun_by_an_add_after_another_attempt_settled_it(
    client, fork
):
    """Both attempts judged B due. The second ends, and nothing is owed any more; a tab that
    still draws B stores its draft, and B is added. Only then does the first one's prune
    arrive."""
    rid = await _book(A, marker=[B])
    async with _two_attempts(rid, fork) as step:
        for n in (0, 0, 1, 1, 1, 1):
            await step(n)
        assert (fork.drawn, await _owed(rid)) == ({A, C}, SQL_NULL)
        fork.draw(B)
        await _set_devices(client, rid, A, B)
    assert (fork.asked, fork.refused_as_older) == ([[B], [B]], 1)
    assert (await _held(rid), fork.drawn, await _owed(rid)) == ({A, B}, {A, B, C}, SQL_NULL)


async def test_a_removal_settles_all_that_is_owed(client, fork):
    """What an earlier edit left owed goes with it, whatever this one removes."""
    rid = await _book(A, B, marker=[C])
    fork.how = "refused"
    await _set_devices(client, rid, A)
    assert (fork.drawn, await _owed(rid)) == ({A, B, C}, sorted([B, C]))
    fork.how = "ok"
    fork.asked.clear()
    new = str(uuid.uuid4())
    await _set_devices(client, rid, A, new)
    await _set_devices(client, rid, A)
    assert fork.asked == [sorted([B, C, new])]
    assert (fork.drawn, await _owed(rid)) == ({A}, SQL_NULL)


async def test_a_removal_overtaken_by_an_add_tries_what_else_is_owed(client, fork):
    """Another client adds B back after its removal committed and before the removal's
    attempt begins."""
    rid = await _book(A, B, marker=[C])
    real = fork_device_set.device_set_to_send

    async def after_b_was_added(*args):
        with patch(READS_THE_SET, new=real):
            await _set_devices(client, rid, A, B)
        return await real(*args)

    with patch(READS_THE_SET, new=after_b_was_added):
        await _set_devices(client, rid, A)
    assert (fork.asked, fork.drawn) == ([[C]], {A, B})
    assert (await _held(rid), await _owed(rid)) == ({A, B}, SQL_NULL)


@pytest.mark.parametrize("edit", [[A], [A, C], [A, B, C]], ids=["removes", "swaps", "adds"])
async def test_an_edit_moves_no_row_in_the_sweeps_rotation(client, fork, edit):
    """The stamp is the sweep's alone, so however often a reservation is edited, its owed
    prune waits no longer for its turn (RES-FORK-17)."""
    rid = await _book(A, B, marker=[C])
    taken = datetime.now(timezone.utc) - timedelta(hours=1)
    async with Session() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(pending_fork_prune_attempted_at=taken)
        )
        await db.commit()
    before = await _stamp(rid)
    fork.how = "refused"
    await _set_devices(client, rid, *edit)
    assert await _stamp(rid) == before
    await _run_pending_prune_reconcile()
    assert (await _stamp(rid) == before) == (await _owed(rid) == SQL_NULL)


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
    with patch(READS_THE_SET, new=AsyncMock(side_effect=OSError("no database"))):
        await _run_pending_prune_reconcile()
    assert (fork.asked, await _owed(rid)) == ([], [B])


# --- The space ------------------------------------------------------------------------

HOWS = ("ok", "refused", "lost", "late", "down", "told_lost")
LAST_HOWS = ("ok", "late", "down", "told_lost")


@pytest.mark.parametrize("first", ["refused", "lost", "late"])
async def test_no_sequence_of_edits_and_ticks_prunes_a_held_device(client, fork, first):
    """B is removed and its prune fails, then two steps of {B off or on, C off or on, a
    tick}: the first under every fate of a call, the last under four of them. A late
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
    assert checked == 216
