"""An instance device is held by the booking that requested it from the moment it exists
(issue #1964, RES-CONFLICT-9), and the provision result attaches it through the booking
gate (RES-CONFLICT-4, RES-DYN-11).

Execution creates a dynamic booking's instance device in inventory before it posts the
provision result, and inventory answers the device with the dynamic-request id it was
created for (`request_id`, INV-DYN-11). Until the result attaches it, the device is in
no reservation's ledger. Every window judgement (create, PATCH-add, the PATCH extension,
`POST /availability`) therefore counts the requesting reservation's window on it while
that reservation is in PENDING, PENDING_PROVISION, or ACTIVE, and the provision result
takes the device locks and judges the reported devices over its window before its status
claim, failing the booking when another reservation holds one there (a booking committed
before the rule shipped).

The invariant: after any interleaving of booking writers and provision results, no two
reservations in RES-CONFLICT-1's statuses hold one exclusive device over overlapping
windows. SQLite has no advisory locks, so this file pins the judgement, the refusals,
and the order of the callback's steps; the concurrency is proven on Postgres by
test_reservation_booking_race_live_pg.py.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from app.services.reservation_service import (
    UpstreamAnswerUnusable,
    WindowConflict,
    create_reservation,
    device_holds,
    update_reservation,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
INTERNAL_TOKEN = "instance-hold-token"
OWNER = uuid.uuid4()
H = timedelta(hours=1)
LIVE = (ReservationStatus.PENDING, ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE)
ENDED = (ReservationStatus.COMPLETED, ReservationStatus.CANCELLED, ReservationStatus.FAILED)


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561). A's window is
    [B, B + 5h), B an hour ahead, so no create here is a start-now booking."""
    global B
    B = datetime.now(timezone.utc).replace(microsecond=0) + H


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class Seed:
    """A dynamic booking A over [B, B + 5h) with one request R, and X, the instance
    device inventory created for R and answers with `request_id` R."""

    def __init__(self):
        self.a = uuid.uuid4()
        self.request = uuid.uuid4()
        self.x = uuid.uuid4()
        self.physical = uuid.uuid4()


async def _insert(
    devices, start, end, *, status=ReservationStatus.PENDING, rid=None, request=None, owner=OWNER
):
    rid = rid or uuid.uuid4()
    async with Session() as s:
        row = Reservation(
            id=rid,
            user_id=owner,
            device_ids=[str(d) for d in devices],
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start,
            end_time=end,
            status=status,
        )
        if request is not None:
            row.dynamic_requests = [ReservationDynamicRequest(id=request, template_id=uuid.uuid4())]
        s.add(row)
        await s.commit()
    return rid


async def _seed(status=ReservationStatus.PENDING_PROVISION) -> Seed:
    seed = Seed()
    await _insert([seed.physical], B, B + 5 * H, status=status, rid=seed.a, request=seed.request)
    return seed


def _device(device_id, *, request=None, exclusive=True):
    record = {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": exclusive,
    }
    if request is not None:
        record["request_id"] = str(request)
    return record


def _inventory(seed, *, exclusive=True, request="seed"):
    """`_fetch_devices` answering X with its request id (or `request`), and any other
    device as a plain exclusive one."""

    async def fetch(ids, token):
        req = seed.request if request == "seed" else request
        return [
            _device(d, request=req, exclusive=exclusive) if d == seed.x else _device(d) for d in ids
        ]

    return fetch


async def _create(devices, start, end):
    body = ReservationCreate(device_ids=list(devices), start_time=start, end_time=end)
    async with Session() as s:
        return await create_reservation(s, body, OWNER, "t")


async def _patch(rid, **body):
    async with Session() as s:
        return await update_reservation(
            s, rid, OWNER, ReservationUpdate.model_validate(body), token="t"
        )


async def _holds(seed, start, end, *, exclude=None, exclusive=None, requests="seed"):
    mapping = {str(seed.x): seed.request} if requests == "seed" else requests
    async with Session() as s:
        [held] = await device_holds(
            s,
            [seed.x],
            start,
            end,
            exclusive_device_ids=exclusive,
            exclude_id=exclude,
            instance_request_ids=mapping,
        )
    return held


@pytest.fixture
def quiet_inventory():
    with patch(f"{SVC}._update_device_statuses", new=AsyncMock()):
        yield


# --- the judgement: device_holds ------------------------------------------------


@pytest.mark.parametrize("status", LIVE)
async def test_an_instance_device_is_held_over_its_requesters_window_while_it_is_live(status):
    seed = await _seed(status)
    held = await _holds(seed, B + 2 * H, B + 3 * H)
    assert not held.free
    assert [(r.start_time, r.end_time, r.reservation_ids) for r in held.busy] == [
        (B, B + 5 * H, (seed.a,))
    ]


@pytest.mark.parametrize("status", ENDED)
async def test_an_ended_requester_holds_nothing(status):
    seed = await _seed(status)
    assert (await _holds(seed, B + 2 * H, B + 3 * H)).free


@pytest.mark.parametrize(
    "window",
    [(5, 6), (-2, 0)],
    ids=["starts-at-the-requesters-end", "ends-at-the-requesters-start"],
)
async def test_a_window_that_only_touches_the_requesters_is_free(window):
    seed = await _seed()
    start, end = (B + window[0] * H, B + window[1] * H)
    assert (await _holds(seed, start, end)).free
    # One microsecond more on the touching side overlaps.
    tick = timedelta(microseconds=1)
    widened = (start - tick, end) if window[0] == 5 else (start, end + tick)
    assert not (await _holds(seed, *widened)).free


async def test_the_requester_itself_is_never_its_own_holder():
    seed = await _seed()
    assert (await _holds(seed, B + 2 * H, B + 3 * H, exclude=seed.a)).free


async def test_a_shared_instance_device_is_never_busy():
    seed = await _seed()
    assert (await _holds(seed, B + 2 * H, B + 3 * H, exclusive=set())).free


@pytest.mark.parametrize("requests", [{}, None, "unknown"], ids=["no-id", "none", "unknown-id"])
async def test_a_device_with_no_known_request_is_judged_by_the_ledger_alone(requests):
    seed = await _seed()
    if requests == "unknown":
        requests = {str(seed.x): uuid.uuid4()}
    assert (await _holds(seed, B + 2 * H, B + 3 * H, requests=requests)).free


async def test_an_attached_instance_device_counts_its_requester_once():
    """After the result attached X, A holds X in the ledger too: one holder, one run."""
    seed = await _seed(ReservationStatus.ACTIVE)
    async with Session() as s:
        row = (await s.execute(select(Reservation).where(Reservation.id == seed.a))).scalar_one()
        row.device_ids = [seed.physical, seed.x]
        await s.commit()
    held = await _holds(seed, B + 2 * H, B + 3 * H)
    assert [r.reservation_ids for r in held.busy] == [(seed.a,)]


async def test_a_requesters_window_joins_a_ledger_run_on_the_device():
    """A booking committed before the rule holds X over [B + 5h, B + 7h): back to back
    with A's window, so the run is [B, B + 7h) with both holders, in start order."""
    seed = await _seed()
    other = await _insert([seed.x], B + 5 * H, B + 7 * H)
    held = await _holds(seed, B + 4 * H, B + 6 * H)
    assert [(r.start_time, r.end_time, r.reservation_ids) for r in held.busy] == [
        (B, B + 7 * H, (seed.a, other))
    ]


async def test_the_request_read_is_one_statement_and_only_when_a_device_carries_an_id():
    """RES-CONFLICT-7: two statements without request ids, three with; never one per
    device."""
    seed = await _seed()
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    from sqlalchemy import event

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        others = [uuid.uuid4() for _ in range(5)]
        async with Session() as s:
            await device_holds(
                s,
                [seed.x, *others],
                B + 2 * H,
                B + 3 * H,
                exclusive_device_ids=None,
                instance_request_ids={
                    str(seed.x): seed.request,
                    **{str(o): uuid.uuid4() for o in others},
                },
            )
        with_ids = len(statements)
        statements.clear()
        async with Session() as s:
            await device_holds(
                s, [seed.x, *others], B + 2 * H, B + 3 * H, exclusive_device_ids=None
            )
        without = len(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
    # Without ids nothing is busy: the overlap read alone. With them: the overlap read,
    # the request read, and the span read for X.
    assert (without, with_ids) == (1, 3)


# --- the writers -------------------------------------------------------------------


async def test_a_create_of_another_bookings_instance_device_is_refused(quiet_inventory):
    seed = await _seed()
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        with pytest.raises(WindowConflict) as refused:
            await _create([seed.x], B + 2 * H, B + 3 * H)
    assert refused.value.detail == (
        f"Time conflict: devices ['{seed.x}'] already reserved in the requested window"
    )
    [held] = refused.value.conflicts
    assert held.free_at == B + 5 * H


async def test_a_create_outside_the_requesters_window_is_kept(quiet_inventory):
    seed = await _seed()
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        made = await _create([seed.x], B + 5 * H, B + 6 * H)
    assert isinstance(made, Reservation)


async def test_a_create_of_a_shared_instance_device_is_kept(quiet_inventory):
    seed = await _seed()
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed, exclusive=False)):
        assert isinstance(await _create([seed.x], B + 2 * H, B + 3 * H), Reservation)


async def test_an_add_of_another_bookings_instance_device_is_refused(quiet_inventory):
    seed = await _seed()
    other = uuid.uuid4()
    c = await _insert([other], B + 2 * H, B + 3 * H)
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        with pytest.raises(WindowConflict) as refused:
            await _patch(c, device_ids=[str(other), str(seed.x)])
    assert refused.value.detail == (
        f"Time conflict: devices ['{seed.x}'] already reserved in the requested window"
    )


async def test_an_extension_over_another_bookings_instance_device_is_refused(quiet_inventory):
    """C holds X from before the rule, back to back with A's window; extending C into
    A's window is refused for X."""
    seed = await _seed()
    c = await _insert([seed.x], B - H, B)
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        with pytest.raises(WindowConflict) as refused:
            await _patch(c, end_time=(B + H).isoformat())
    assert refused.value.detail == (
        f"Time conflict: devices ['{seed.x}'] already reserved in the extended window"
    )


@pytest.mark.parametrize("request_id", ["not-a-uuid", 7, True, ["x"]])
async def test_an_inventory_answer_with_a_malformed_request_id_is_unusable(
    quiet_inventory, request_id
):
    """A device record whose `request_id` is neither null nor a UUID string makes the
    whole answer unusable (503), and nothing is written."""
    seed = await _seed()
    record = {**_device(seed.x), "request_id": request_id}
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{svc.settings.inventory_service_url}/devices/batch").mock(
            return_value=httpx.Response(200, json={"items": [record]})
        )
        with pytest.raises(UpstreamAnswerUnusable):
            await _create([seed.x], B + 6 * H, B + 7 * H)
    async with Session() as s:
        assert len((await s.execute(select(Reservation))).scalars().all()) == 1


@pytest.mark.parametrize("request_id", ["absent", None, "uuid"])
async def test_an_inventory_answer_with_a_null_absent_or_uuid_request_id_is_usable(
    quiet_inventory, request_id
):
    seed = await _seed()
    record = _device(seed.x)
    if request_id != "absent":
        record["request_id"] = str(uuid.uuid4()) if request_id == "uuid" else None
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{svc.settings.inventory_service_url}/devices/batch").mock(
            return_value=httpx.Response(200, json={"items": [record]})
        )
        assert isinstance(await _create([seed.x], B + 6 * H, B + 7 * H), Reservation)


# --- the provision result ----------------------------------------------------------


def _system_read(exclusive=True):
    async def read(ids):
        return [{"id": str(d), "exclusive": exclusive} for d in ids]

    return read


@pytest.fixture
async def internal(monkeypatch):
    monkeypatch.setattr("app.routers.reservations.settings.internal_api_token", INTERNAL_TOKEN)

    async def db():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_db] = db
    with (
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._release_exclusive_devices_best_effort", new=AsyncMock()),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:

            async def post(rid, device_ids, succeeded=True):
                return await ac.post(
                    f"/internal/{rid}/provision-result",
                    headers={"X-Internal-Token": INTERNAL_TOKEN},
                    json={
                        "succeeded": succeeded,
                        "device_ids": [str(d) for d in device_ids],
                        "error": None,
                    },
                )

            yield post
    app.dependency_overrides.clear()


async def _row(rid):
    async with Session() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _subjects():
    async with Session() as s:
        return [e.subject for e in (await s.execute(select(OutboxEvent))).scalars().all()]


async def test_a_result_whose_device_another_booking_holds_fails_the_booking(internal, caplog):
    seed = await _seed()
    other = await _insert([seed.x], B + 2 * H, B + 3 * H)
    with patch(f"{SVC}._fetch_devices_best_effort", new=_system_read()):
        with caplog.at_level(logging.ERROR, logger=svc.logger.name):
            resp = await internal(seed.a, [seed.x])
    assert resp.status_code == 200
    assert resp.json() == {"reservation_id": str(seed.a), "status": "FAILED", "applied": True}
    row = await _row(seed.a)
    assert row.status == ReservationStatus.FAILED
    assert row.ended_at is not None
    assert set(row.device_ids) == {seed.physical}
    assert await _subjects() == ["herd.reservations.failed"]
    [record] = [r for r in caplog.records if getattr(r, "action", None)]
    assert record.action == "reservation_provision_result_conflict"
    assert record.device_ids == [str(seed.x)]
    assert record.holder_reservation_ids == [str(other)]
    svc._release_exclusive_devices_best_effort.assert_awaited_once()
    svc._archive_reservation_fork_best_effort.assert_awaited_once_with(seed.a)


@pytest.mark.parametrize(
    "holder",
    ["after-the-window", "before-the-window", "completed", "cancelled", "shared-device"],
)
async def test_a_result_with_no_overlapping_holder_activates(internal, holder):
    seed = await _seed()
    windows = {"after-the-window": (5, 6), "before-the-window": (-1, 0)}
    start, end = windows.get(holder, (2, 3))
    status = {
        "completed": ReservationStatus.COMPLETED,
        "cancelled": ReservationStatus.CANCELLED,
    }.get(holder, ReservationStatus.PENDING)
    await _insert([seed.x], B + start * H, B + end * H, status=status)
    read = _system_read(exclusive=holder != "shared-device")
    with patch(f"{SVC}._fetch_devices_best_effort", new=read):
        resp = await internal(seed.a, [seed.x])
    assert resp.json()["status"] == "ACTIVE"
    assert set((await _row(seed.a)).device_ids) == {seed.physical, seed.x}
    assert await _subjects() == ["herd.reservations.created"]


async def test_a_device_the_result_cannot_read_is_judged_exclusive(internal):
    seed = await _seed()
    await _insert([seed.x], B + 2 * H, B + 3 * H)

    async def unreadable(ids):
        return [RuntimeError("no answer") for _ in ids]

    with patch(f"{SVC}._fetch_devices_best_effort", new=unreadable):
        resp = await internal(seed.a, [seed.x])
    assert resp.json()["status"] == "FAILED"


def _system_read_with_request(device, request_id, *, exclusive=True):
    """The internal read answering `device` with `request_id` (any value) and
    `exclusive`, and every other device as a plain exclusive one."""

    async def read(ids):
        return [
            {"id": str(d), "exclusive": exclusive, "request_id": request_id}
            if d == device
            else {"id": str(d), "exclusive": True}
            for d in ids
        ]

    return read


@pytest.mark.parametrize("status", LIVE)
async def test_a_result_reporting_another_live_bookings_instance_device_fails(
    internal, caplog, status
):
    """Execution's answer reports X, which inventory answers as the instance device of
    C's request: C holds X over its window from the moment X exists (RES-CONFLICT-9),
    though no ledger row names X, so A's result attaches nothing and fails A."""
    seed = await _seed()
    other_request = uuid.uuid4()
    c = await _insert([uuid.uuid4()], B + 2 * H, B + 3 * H, status=status, request=other_request)
    read = _system_read_with_request(seed.x, str(other_request))
    with patch(f"{SVC}._fetch_devices_best_effort", new=read):
        with caplog.at_level(logging.ERROR, logger=svc.logger.name):
            resp = await internal(seed.a, [seed.x])
    assert resp.json() == {"reservation_id": str(seed.a), "status": "FAILED", "applied": True}
    assert set((await _row(seed.a)).device_ids) == {seed.physical}
    assert await _subjects() == ["herd.reservations.failed"]
    [record] = [r for r in caplog.records if getattr(r, "action", None)]
    assert record.action == "reservation_provision_result_conflict"
    assert (record.device_ids, record.holder_reservation_ids) == ([str(seed.x)], [str(c)])


@pytest.mark.parametrize("case", ["own-request", "ended-requester", "outside-the-window"])
async def test_a_result_whose_instance_device_names_no_other_live_overlapping_booking_activates(
    internal, case
):
    """X answered with A's own request id, with the request of a booking that has ended,
    or of one whose window does not meet A's: A's result attaches X."""
    seed = await _seed()
    other_request = uuid.uuid4()
    if case == "ended-requester":
        await _insert(
            [uuid.uuid4()],
            B + 2 * H,
            B + 3 * H,
            status=ReservationStatus.CANCELLED,
            request=other_request,
        )
    elif case == "outside-the-window":
        await _insert([uuid.uuid4()], B + 5 * H, B + 6 * H, request=other_request)
    request = seed.request if case == "own-request" else other_request
    with patch(
        f"{SVC}._fetch_devices_best_effort", new=_system_read_with_request(seed.x, str(request))
    ):
        resp = await internal(seed.a, [seed.x])
    assert resp.json()["status"] == "ACTIVE"
    assert set((await _row(seed.a)).device_ids) == {seed.physical, seed.x}


@pytest.mark.parametrize("request_id", ["not-a-uuid", 7, ["x"]])
@pytest.mark.parametrize("held", [False, True], ids=["no-holder", "ledger-holder"])
async def test_a_result_device_answered_with_a_malformed_request_id_is_unread(
    internal, request_id, held
):
    """A request id that is neither null nor a UUID string makes that device unread:
    judged exclusive though its answer says shared, with no request id. With no holder
    it attaches; with a ledger holder over A's window it fails A."""
    seed = await _seed()
    if held:
        await _insert([seed.x], B + 2 * H, B + 3 * H)
    read = _system_read_with_request(seed.x, request_id, exclusive=False)
    with patch(f"{SVC}._fetch_devices_best_effort", new=read):
        resp = await internal(seed.a, [seed.x])
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == ("FAILED" if held else "ACTIVE")


async def test_the_result_locks_its_devices_once_before_its_status_claim(internal):
    seed = await _seed()
    second = uuid.uuid4()
    steps: list[tuple] = []
    real_locks, real_claim = svc._acquire_device_locks, svc._claim_provision_transition

    async def locks(db, device_ids):
        steps.append(("lock", tuple(sorted(str(d) for d in device_ids))))
        await real_locks(db, device_ids)

    async def claim(*args, **kwargs):
        steps.append(("claim",))
        return await real_claim(*args, **kwargs)

    async def read(ids):
        steps.append(("http",))
        return [{"id": str(d), "exclusive": True} for d in ids]

    with (
        patch(f"{SVC}._acquire_device_locks", new=locks),
        patch(f"{SVC}._claim_provision_transition", new=claim),
        patch(f"{SVC}._fetch_devices_best_effort", new=read),
    ):
        resp = await internal(seed.a, [second, seed.x, second])
    assert resp.json()["status"] == "ACTIVE"
    assert steps == [("http",), ("lock", tuple(sorted((str(second), str(seed.x))))), ("claim",)]


@pytest.mark.parametrize("case", ["failure", "no-devices"])
async def test_a_result_that_attaches_nothing_reads_and_locks_nothing(internal, case):
    seed = await _seed()
    gate = AsyncMock()
    read = AsyncMock()
    with (
        patch(f"{SVC}._claim_device_windows", new=gate),
        patch(f"{SVC}._fetch_devices_best_effort", new=read),
    ):
        resp = await internal(seed.a, [] if case == "no-devices" else [seed.x], case != "failure")
    assert resp.json()["status"] == ("FAILED" if case == "failure" else "ACTIVE")
    gate.assert_not_awaited()
    read.assert_not_awaited()


async def test_a_result_that_loses_its_status_claim_after_the_gate_keeps_nothing(internal):
    """A cancel committed between the result's read of the row and its claim: the
    claim loses, nothing is attached or staged, and the transaction (with the device
    locks) is over."""
    seed = await _seed()
    real_gate = svc._claim_device_windows

    async def gate_then_cancel(db, claims):
        await real_gate(db, claims)
        async with Session() as other:
            row = (
                await other.execute(select(Reservation).where(Reservation.id == seed.a))
            ).scalar_one()
            row.status = ReservationStatus.CANCELLED
            await other.commit()

    with (
        patch(f"{SVC}._claim_device_windows", new=gate_then_cancel),
        patch(f"{SVC}._fetch_devices_best_effort", new=_system_read()),
    ):
        resp = await internal(seed.a, [seed.x])
    assert resp.json() == {"reservation_id": str(seed.a), "status": "CANCELLED", "applied": False}
    assert set((await _row(seed.a)).device_ids) == {seed.physical}
    assert await _subjects() == []


# --- through the routes ------------------------------------------------------------


@pytest.fixture
async def user_client():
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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        yield ac
    app.dependency_overrides.clear()


async def test_the_create_route_answers_the_409_with_the_requesters_run(
    user_client, quiet_inventory
):
    seed = await _seed()
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        resp = await user_client.post(
            "/",
            json={
                "device_ids": [str(seed.x)],
                "start_time": (B + 2 * H).isoformat(),
                "end_time": (B + 3 * H).isoformat(),
                "purpose": "t",
            },
        )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["detail"] == (
        f"Time conflict: devices ['{seed.x}'] already reserved in the requested window"
    )
    [entry] = body["conflicts"]
    assert entry["device_id"] == str(seed.x)
    assert len(entry["busy"]) == 1


async def test_availability_answers_the_instance_device_busy_with_its_requester(
    user_client,
):
    seed = await _seed()
    with patch(f"{SVC}._fetch_devices", new=_inventory(seed)):
        resp = await user_client.post(
            "/availability",
            json={
                "device_ids": [str(seed.x)],
                "start_time": (B + 2 * H).isoformat(),
                "end_time": (B + 3 * H).isoformat(),
            },
        )
        excluded = await user_client.post(
            "/availability",
            json={
                "device_ids": [str(seed.x)],
                "start_time": (B + 2 * H).isoformat(),
                "end_time": (B + 3 * H).isoformat(),
                "exclude_reservation_id": str(seed.a),
            },
        )
    assert resp.status_code == 200, resp.text
    [device] = resp.json()["devices"]
    assert device["free"] is False
    assert [run["reservation_ids"] for run in device["busy"]] == [[str(seed.a)]]
    assert excluded.json()["devices"][0]["free"] is True
