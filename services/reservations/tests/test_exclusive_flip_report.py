"""A booking writer that judged a device shared reads it again after its commit and
reports a hold over another reservation's when the device became exclusive meanwhile
(issue #1965, RES-CONFLICT-10).

Every booking writer reads which of its devices are exclusive before it takes their
locks (no HTTP call under the device locks, RES-CONFLICT-4), so a template made
exclusive inside that gap can leave the writer judging the device shared and
committing a window over another writer's. By decision (the issue's option 2) the
writer detects it after the fact: the devices it judged shared are read again after its
commit, and each one now exclusive that another holding reservation holds over the
claim's window is logged at WARNING as `reservation_exclusive_hold_overlap` with both
reservation ids. Nothing is undone, the answer is unchanged, and a device that stays
shared is never reported.

The fake inventory here answers shared on the first read and exclusive on the second,
which is what the writer sees when the flip lands between its read and its commit; the
other reservation is seeded as if another writer committed it in that gap. The real
interleaving is staged on Postgres in test_reservation_booking_race_live_pg.py.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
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
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
OWNER = uuid.uuid4()
H = timedelta(hours=1)
FLIP = "reservation_exclusive_hold_overlap"
UNREAD = "reservation_exclusive_recheck_failed"


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global B
    B = datetime.now(timezone.utc).replace(microsecond=0) + 2 * H


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


D, E = sorted((uuid.uuid4() for _ in range(2)), key=str)


async def _insert(devices, start, end, *, status=ReservationStatus.PENDING, request=None):
    rid = uuid.uuid4()
    async with Session() as s:
        row = Reservation(
            id=rid,
            user_id=OWNER,
            device_ids=[str(d) for d in devices],
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start,
            end_time=end,
            status=status,
        )
        if request is not None:
            row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
        s.add(row)
        await s.commit()
    return rid


class Inventory:
    """`_fetch_devices` answering each device in `flips` shared on its first read and
    exclusive from then on, every device in `shared` always shared, the rest always
    exclusive; `fail_after` makes every read after that many fail."""

    def __init__(self, flips=(), shared=(), fail_after=None):
        self.flips, self.shared, self.fail_after = set(flips), set(shared), fail_after
        self.reads: list[list[uuid.UUID]] = []

    async def __call__(self, ids, token):
        self.reads.append(list(ids))
        if self.fail_after is not None and len(self.reads) > self.fail_after:
            raise RuntimeError("inventory unreachable")
        first = len(self.reads) == 1
        return [
            {
                "id": str(d),
                "name": f"dev-{str(d)[:8]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": not (d in self.shared or (d in self.flips and first)),
            }
            for d in ids
        ]


def _reports(caplog, action=FLIP):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


async def _create(devices, start, end):
    body = ReservationCreate(device_ids=list(devices), start_time=start, end_time=end)
    async with Session() as s:
        return await svc.create_reservation(s, body, OWNER, "t")


async def _patch(rid, **body):
    async with Session() as s:
        return await svc.update_reservation(
            s, rid, OWNER, ReservationUpdate.model_validate(body), token="t"
        )


@pytest.fixture(autouse=True)
def quiet_inventory_writes():
    with patch(f"{SVC}._update_device_statuses", new=AsyncMock()):
        yield


async def _write(writer, other_window=(2, 3)):
    """Seed the other holder of D over `other_window` (hours past B), then run
    `writer`; each writer's own claim on D covers [B + 2h, B + 3h)."""
    other = await _insert([D], B + other_window[0] * H, B + other_window[1] * H)
    if writer == "create":
        made = await _create([D], B + 2 * H, B + 3 * H)
    elif writer == "extend":
        mine = await _insert([D], B, B + 2 * H)
        made = await _patch(mine, end_time=(B + 3 * H).isoformat())
    else:
        mine = await _insert([E], B + 2 * H, B + 3 * H)
        made = await _patch(mine, device_ids=[str(E), str(D)])
    return other, made


WRITERS = ["create", "extend", "add"]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_that_judged_a_device_shared_reports_it_once_it_reads_exclusive(
    writer, caplog
):
    inventory = Inventory(flips=[D])
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            other, made = await _write(writer)
    assert isinstance(made, Reservation)
    [report] = _reports(caplog)
    assert (report.reservation_id, report.other_reservation_id, report.device_id) == (
        str(made.id),
        str(other),
        str(D),
    )
    assert report.levelno == logging.WARNING
    assert report.getMessage() == (
        f"Reservation {made.id} and reservation {other} hold device {D} over overlapping "
        f"windows: the device became exclusive after reservation {made.id} judged it shared"
    )
    # The read again asks only for what was judged shared.
    assert inventory.reads[-1] == [D]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_device_that_stays_shared_is_never_reported(writer, caplog):
    inventory = Inventory(shared=[D])
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []
    assert inventory.reads[-1] == [D]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_that_judged_every_device_exclusive_reads_nothing_again(writer, caplog):
    inventory = Inventory()
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer, other_window=(5, 6))
    assert isinstance(made, Reservation)
    assert len(inventory.reads) == 1
    assert _reports(caplog) == [] and _reports(caplog, UNREAD) == []


@pytest.mark.parametrize("window", [(3, 4), (1, 2)], ids=["after", "before"])
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_flipped_device_with_no_overlapping_holder_is_not_reported(writer, window, caplog):
    """The other holder touches the claim's window on one side only (half-open)."""
    with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            if writer == "extend" and window == (1, 2):
                window = (0, 1)  # the extension's claim is [B + 2h, B + 3h) only
            _, made = await _write(writer, other_window=window)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []


@pytest.mark.parametrize("status", [ReservationStatus.CANCELLED, ReservationStatus.COMPLETED])
async def test_an_ended_reservation_is_not_a_holder(status, caplog):
    await _insert([D], B + 2 * H, B + 3 * H, status=status)
    with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            made = await _create([D], B + 2 * H, B + 3 * H)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_failed_read_again_is_logged_and_the_write_stands(writer, caplog):
    inventory = Inventory(flips=[D], fail_after=1)
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []
    [unread] = _reports(caplog, UNREAD)
    assert (unread.reservation_id, unread.device_ids) == (str(made.id), [str(D)])


# A create whose row ends holding no window reports nothing. Each case below is one
# where a report WOULD speak: D judged shared and read exclusive on any later read,
# another reservation holding D over the create's window, so a report run by mistake
# reads again and logs the pair. The create also books the exclusive device E, so it
# owes the inventory flip whose failure or lost race is under test.


async def test_a_create_that_ends_failed_reports_nothing(caplog):
    """The flip of E is refused on every attempt: the row lands FAILED and the create
    raises. Nothing is read again and nothing is logged as a report."""
    from app.services.reservation_service import StatusBatchNotApplied

    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _insert([D], now, now + H)
    inventory = Inventory(flips=[D])
    refused = AsyncMock(side_effect=StatusBatchNotApplied("inventory answered 409"))
    with (
        patch(f"{SVC}._fetch_devices", new=inventory),
        patch(f"{SVC}._update_device_statuses", new=refused),
        patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        with pytest.raises(svc.UpstreamUnavailable):
            await _create([D, E], now, now + H)
    [row] = [r for r in await _all_rows() if set(r.device_ids) == {D, E}]
    assert row.status == ReservationStatus.FAILED
    assert refused.await_count == 3
    assert len(inventory.reads) == 1
    assert _reports(caplog) == [] and _reports(caplog, UNREAD) == []


async def test_a_create_that_loses_its_activation_to_a_cancel_reports_nothing(caplog):
    """A cancel commits between the flip of E and the create's compare-and-swap into
    ACTIVE: the create returns the CANCELLED row. Nothing is read again and nothing is
    logged as a report."""
    from sqlalchemy import update

    real_claim = svc._claim_provision_transition

    async def cancel_first(db, reservation_id, new_status, *, ended_at=None):
        await db.execute(
            update(Reservation)
            .where(Reservation.id == reservation_id)
            .values(status=ReservationStatus.CANCELLED, ended_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return await real_claim(db, reservation_id, new_status, ended_at=ended_at)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _insert([D], now, now + H)
    inventory = Inventory(flips=[D])
    fork = AsyncMock()
    with (
        patch(f"{SVC}._fetch_devices", new=inventory),
        patch(f"{SVC}._claim_provision_transition", new=cancel_first),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=fork),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        made = await _create([D, E], now, now + H)
    assert made.status == ReservationStatus.CANCELLED
    fork.assert_not_awaited()
    assert [r.action for r in caplog.records if hasattr(r, "action")].count(
        "reservation_create_lost_race"
    ) == 1
    assert len(inventory.reads) == 1
    assert _reports(caplog) == [] and _reports(caplog, UNREAD) == []


async def test_the_provision_result_reads_again_through_the_internal_route(caplog, monkeypatch):
    """The provision result judges its reported devices as the system does; a device it
    read shared and reads exclusive after its commit is reported like any writer's."""
    a = await _insert([E], B, B + 5 * H, status=ReservationStatus.PENDING_PROVISION, request=True)
    other = await _insert([D], B + H, B + 2 * H)
    reads = []

    async def system(ids):
        reads.append(list(ids))
        return [{"id": str(d), "exclusive": len(reads) > 1} for d in ids]

    with (
        patch(f"{SVC}._fetch_devices_best_effort", new=system),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        async with Session() as s:
            row, applied = await svc.apply_provision_result(s, a, succeeded=True, device_ids=[D])
    assert applied and row.status == ReservationStatus.ACTIVE
    [report] = _reports(caplog)
    assert (report.reservation_id, report.other_reservation_id) == (str(a), str(other))
    assert reads == [[D], [D]]


async def test_the_routes_keep_their_answers_when_they_report(caplog):
    async def db():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    other = await _insert([D], B + 2 * H, B + 3 * H)
    mine = await _insert([D], B, B + 2 * H)
    try:
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
                with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
                    created = await ac.post(
                        "/",
                        json={
                            "device_ids": [str(D)],
                            "start_time": (B + 2 * H).isoformat(),
                            "end_time": (B + 3 * H).isoformat(),
                            "purpose": "t",
                        },
                    )
                with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
                    patched = await ac.patch(f"/{mine}", json={"end_time": (B + 3 * H).isoformat()})
    finally:
        app.dependency_overrides.clear()
    assert created.status_code == 201, created.text
    assert patched.status_code == 200, patched.text
    pairs = {(r.reservation_id, r.other_reservation_id) for r in _reports(caplog)}
    made = created.json()["id"]
    assert (made, str(other)) in pairs
    assert (str(mine), str(other)) in pairs and (str(mine), made) in pairs


# --- the report is advice: it never changes the answer or skips a step ---------------
#
# Each writer below judges D shared on its first read and reads it exclusive again after
# its commit, with another reservation holding D over the writer's window, so its report
# reaches the ledger lookup. The fault is injected into the report alone: the lookup
# raising a database error, the read again raising, or the read again cancelled. Every
# step the writer owes must be done whatever the report does, and the answer must stand.

G, F = sorted((uuid.uuid4() for _ in range(2)), key=str)
SECRET_TEXT = "connection to 10.9.8.7 lost: password authentication"
RECHECK_TEXT = (
    "Reservation {rid}: the check for holds over a device made exclusive after it was "
    "judged shared did not complete ({cls})"
)


class _Rereads:
    """The writer's device read: D shared on the first read and exclusive after, every
    other device exclusive. Every read after the first raises `fault` when one is
    given. `system=True` answers in the shape of `_fetch_devices_best_effort`."""

    def __init__(self, fault=None, *, system=False):
        self.fault, self.system = fault, system
        self.reads: list[list[uuid.UUID]] = []

    async def __call__(self, ids, token=None):
        self.reads.append(list(ids))
        first = len(self.reads) == 1
        if not first and self.fault is not None:
            raise self.fault
        if self.system:
            return [{"id": str(d), "exclusive": not (d == D and first)} for d in ids]
        return [
            {
                "id": str(d),
                "name": f"dev-{str(d)[:8]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": not (d == D and first),
            }
            for d in ids
        ]


def _lookup_fails():
    from sqlalchemy.exc import OperationalError

    async def lookup(*args, **kwargs):
        raise OperationalError("SELECT holding windows", {}, Exception(SECRET_TEXT))

    return lookup


async def _outbox_subjects(rid):
    from app.models.outbox import OutboxEvent
    from sqlalchemy import select

    async with Session() as s:
        rows = (await s.execute(select(OutboxEvent))).scalars().all()
    return sorted(e.subject for e in rows if e.payload.get("reservation_id") == str(rid))


async def _row(rid):
    from sqlalchemy import select

    async with Session() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _run_writer(writer, fault):
    """Run `writer` with `fault` in its report. Returns (outcome, rid, steps): the
    writer's answer (or the exception it raised), the row it wrote, and the mocks of
    the steps it owes after its commit."""
    from contextlib import ExitStack

    lookup_fault = fault == "lookup"
    reread_fault = {
        "lookup": None,
        "read": RuntimeError(SECRET_TEXT),
        "cancel": asyncio.CancelledError(),
    }[fault]
    steps = {
        "fork": AsyncMock(),
        "release": AsyncMock(),
        "prune": AsyncMock(),
    }
    with ExitStack() as stack:
        stack.enter_context(patch(f"{SVC}._create_reservation_fork_best_effort", new=steps["fork"]))
        stack.enter_context(
            patch(f"{SVC}._release_exclusive_devices_best_effort", new=steps["release"])
        )
        stack.enter_context(
            patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=steps["prune"])
        )
        if lookup_fault:
            stack.enter_context(patch(f"{SVC}._holding_windows", new=_lookup_fails()))
        if writer == "create":
            now = datetime.now(timezone.utc).replace(microsecond=0)
            await _insert([D], now, now + H)
            stack.enter_context(patch(f"{SVC}._fetch_devices", new=_Rereads(reread_fault)))
            body = ReservationCreate(device_ids=[D, E], start_time=now, end_time=now + H)
            async with Session() as s:
                try:
                    made = await svc.create_reservation(s, body, OWNER, "t")
                except BaseException as exc:  # noqa: BLE001
                    made = exc
            rows = [r for r in await _all_rows() if set(r.device_ids) == {D, E}]
            return made, rows[0].id, steps
        if writer == "patch":
            mine = await _insert([E, F], B, B + 3 * H, status=ReservationStatus.ACTIVE)
            await _insert([D], B + 2 * H, B + 3 * H)
            stack.enter_context(patch(f"{SVC}._fetch_devices", new=_Rereads(reread_fault)))
            body = ReservationUpdate(device_ids=[E, D, G])
            async with Session() as s:
                try:
                    made = await svc.update_reservation(s, mine, OWNER, body, token="t")
                except BaseException as exc:  # noqa: BLE001
                    made = exc
            return made, mine, steps
        a = await _insert(
            [E], B, B + 5 * H, status=ReservationStatus.PENDING_PROVISION, request=True
        )
        await _insert([D], B + H, B + 2 * H)
        stack.enter_context(
            patch(f"{SVC}._fetch_devices_best_effort", new=_Rereads(reread_fault, system=True))
        )
        async with Session() as s:
            try:
                made = await svc.apply_provision_result(s, a, succeeded=True, device_ids=[D])
            except BaseException as exc:  # noqa: BLE001
                made = exc
        return made, a, steps


async def _all_rows():
    from sqlalchemy import select

    async with Session() as s:
        return (await s.execute(select(Reservation))).scalars().all()


async def _assert_every_step_done(writer, rid, steps):
    """What each writer owes after its commit, read from its outcome: the row, the
    outbox, inventory's status write, and the follow-on calls."""
    row = await _row(rid)
    statuses = svc._update_device_statuses
    if writer == "create":
        assert row.status == ReservationStatus.ACTIVE
        assert set(row.device_ids) == {D, E}
        # The inventory flip of the exclusive device, then activation, then the fork.
        statuses.assert_awaited_once_with([E], "RESERVED", raise_on_failure=True)
        assert await _outbox_subjects(rid) == ["herd.reservations.created"]
        steps["fork"].assert_awaited_once()
        assert steps["fork"].await_args.args[0] == rid
    elif writer == "patch":
        assert row.status == ReservationStatus.ACTIVE
        assert set(row.device_ids) == {E, D, G}
        # The added exclusive device held, the removed one released, its wiring pruned.
        statuses.assert_awaited_once_with([G], "RESERVED", raise_on_failure=True)
        steps["release"].assert_awaited_once()
        assert steps["release"].await_args.args[:2] == (rid, [F])
        steps["prune"].assert_awaited_once_with(rid, [F])
        assert await _outbox_subjects(rid) == ["herd.reservations.updated"]
    else:
        assert row.status == ReservationStatus.ACTIVE
        assert set(row.device_ids) == {E, D}
        assert await _outbox_subjects(rid) == ["herd.reservations.created"]
        steps["fork"].assert_awaited_once()
        assert steps["fork"].await_args.args[0] == rid


def _text_of(record) -> str:
    return " ".join([record.getMessage(), *(repr(v) for v in vars(record).values())])


WRITERS_ALL = ["create", "patch", "result"]


@pytest.mark.parametrize("fault", ["lookup", "read"])
@pytest.mark.parametrize("writer", WRITERS_ALL)
async def test_a_report_that_fails_keeps_the_answer_and_every_step(writer, fault, caplog):
    """A database error in the ledger lookup, or a read again that raises, is logged
    once as `reservation_exclusive_recheck_failed` with no exception text, and the
    writer answers as it would have and has done every step it owes."""
    with caplog.at_level(logging.DEBUG, logger=svc.logger.name):
        made, rid, steps = await _run_writer(writer, fault)
    if writer == "result":
        row, applied = made
        assert applied is True and row.status == ReservationStatus.ACTIVE
    else:
        assert isinstance(made, Reservation), made
        assert made.status == ReservationStatus.ACTIVE
        # The answered row is usable: nothing the report did expired or detached it.
        assert {str(d) for d in made.device_ids} == {str(d) for d in (await _row(rid)).device_ids}
    await _assert_every_step_done(writer, rid, steps)
    [failed] = _reports(caplog, UNREAD)
    assert failed.levelno == logging.WARNING
    assert failed.reservation_id == str(rid)
    if fault == "lookup":
        assert failed.getMessage() == RECHECK_TEXT.format(rid=rid, cls="OperationalError")
        assert failed.error_class == "OperationalError"
    else:
        assert failed.device_ids == [str(D)]
    assert _reports(caplog) == []
    for record in caplog.records:
        assert SECRET_TEXT not in _text_of(record), record.getMessage()
        assert record.exc_info is None


@pytest.mark.parametrize("writer", WRITERS_ALL)
async def test_a_cancelled_report_comes_after_every_step_the_writer_owes(writer):
    """The read again is cancelled: the cancellation propagates out of the writer, as a
    cancellation must, and by then every step the writer owes is done, so the report
    is the writer's last step."""
    made, rid, steps = await _run_writer(writer, "cancel")
    assert isinstance(made, asyncio.CancelledError), made
    await _assert_every_step_done(writer, rid, steps)


async def test_a_failed_report_leaves_the_route_answer_unchanged(caplog):
    """Through the route: a create whose report's lookup fails answers 201 with the row."""

    async def db():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    await _insert([D], B + 2 * H, B + 3 * H)
    try:
        with (
            patch(f"{SVC}._fetch_devices", new=_Rereads()),
            patch(f"{SVC}._holding_windows", new=_lookup_fails()),
            caplog.at_level(logging.WARNING, logger=svc.logger.name),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
                created = await ac.post(
                    "/",
                    json={
                        "device_ids": [str(D)],
                        "start_time": (B + 2 * H).isoformat(),
                        "end_time": (B + 3 * H).isoformat(),
                        "purpose": "t",
                    },
                )
    finally:
        app.dependency_overrides.clear()
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "PENDING"
    assert created.json()["device_ids"] == [str(D)]
    [failed] = _reports(caplog, UNREAD)
    assert failed.error_class == "OperationalError"
