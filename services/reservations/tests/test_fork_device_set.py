"""The number of a reservation's device set (RES-FORK-28): what raises it, what a call to
cabling carries, and what follows when cabling was told a higher one.

Over the real routes and services on SQLite, with cabling faked at the call. The orders in
which edits, saves, and prunes can reach cabling are `test_fork_device_set_live_pg.py`.
"""

import ast
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers import reservations as routes
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationUpdate
from app.services import reservation_service as svc
from app.services.fork_device_set import (
    DEVICE_SET_TRIES,
    DeviceSet,
    DeviceSetKeptChanging,
    device_set_to_send,
    for_device_set,
    told_number,
)
from app.services.upstream_failure import UpstreamUnavailable
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

SVC = "app.services.reservation_service"
Session = async_sessionmaker(engine, expire_on_commit=False)
OWNER = uuid.uuid4()
A, B, C, D = (uuid.uuid4() for _ in range(4))
ACTIVE, PENDING = ReservationStatus.ACTIVE, ReservationStatus.PENDING


@pytest.fixture(autouse=True)
async def _database(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "t")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = get_db
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as made:
        yield made


async def _book(*devices, status=ACTIVE, number=None) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=1) if status == ACTIVE else now + timedelta(hours=1)
    row = Reservation(
        id=uuid.uuid4(),
        user_id=OWNER,
        topology_type=TopologyType.PHYSICAL,
        start_time=start,
        end_time=start + timedelta(hours=4),
        status=status,
    )
    row.add_devices(devices, {})
    if number is not None:
        row.device_set_number = number
    async with Session() as db:
        db.add(row)
        await db.commit()
    return row.id


async def _row(rid) -> Reservation:
    async with Session() as db:
        return (await db.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _number(rid) -> int:
    return (await _row(rid)).device_set_number


def _refusal(told) -> httpx.Response:
    detail = {"error": FORK_DEVICE_SET_CHANGED_ERROR, "message": "m", "number": told}
    return httpx.Response(409, json={"detail": detail})


# --- what raises it ---


@pytest.mark.parametrize(
    ("devices", "raised"),
    [
        pytest.param([A, B], 0, id="the_same"),
        pytest.param([B, A, A], 0, id="the_same_named_again"),
        pytest.param([A, B, C], 1, id="one_joins"),
        pytest.param([A, B, C, D], 1, id="two_join"),
        pytest.param([A], 1, id="one_leaves"),
        pytest.param([A, C], 2, id="one_joins_and_one_leaves"),
        pytest.param([C, D], 2, id="all_change"),
    ],
)
def test_a_change_of_the_set_raises_its_number(devices, raised):
    row = Reservation()
    row.add_devices([A, B], {})
    assert row.device_set_number == 1
    row.replace_devices(devices, {}, name_kept=True)
    assert row.device_set_number == 1 + raised
    assert {m.device_id for m in row.devices} == set(devices)


@pytest.mark.parametrize(("devices", "number"), [([A], 4), ([A, C, C], 5), ([], 4)])
def test_devices_that_join_raise_the_number_once(devices, number):
    row = Reservation(device_set_number=4)
    row.device_ids = [A]
    row.add_devices(devices, {})
    assert row.device_set_number == number


MEMBERSHIP_WRITES = (
    "ReservationDevice(",
    "insert(ReservationDevice",
    "delete(ReservationDevice",
    "self.devices.append(",
    "self.devices.remove(",
)


def _functions_that_write(tree: ast.Module) -> set[str]:
    return {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and ast.unparse(node).startswith(MEMBERSHIP_WRITES)
    }


def _assigns_the_set(node: ast.AST) -> bool:
    """`<something>.device_ids = ...` or `.devices = ...`, but not an exception's own."""
    return isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Attribute)
        and target.attr in ("device_ids", "devices")
        and ast.unparse(target.value) != "self"
        for target in node.targets
    )


def test_only_the_two_writers_of_the_set_write_a_membership():
    """Each of the two raises its number with the change."""
    writers, assignments = set(), []
    for path in sorted((Path(__file__).resolve().parents[1] / "app").rglob("*.py")):
        tree = ast.parse(path.read_text())
        writers |= {(path.name, name) for name in _functions_that_write(tree)}
        assignments += [(path.name, n.lineno) for n in ast.walk(tree) if _assigns_the_set(n)]
    assert writers == {("reservation.py", "add_devices"), ("reservation.py", "replace_devices")}
    assert assignments == []


# --- the read ---


async def test_the_set_is_read_with_its_number_and_status():
    rid = await _book(A, B, number=6)
    await _book(C, number=9)
    found = await device_set_to_send(rid)
    assert (found.number, set(found.device_ids), found.status) == (6, {A, B}, ACTIVE)
    fields = found.as_fields()
    assert (fields["device_set_number"], sorted(fields["member_device_ids"])) == (
        6,
        sorted([str(A), str(B)]),
    )


@pytest.mark.parametrize(("told", "number"), [(None, 6), (5, 6), (6, 6), (7, 8), (9, 10)])
async def test_a_number_goes_past_one_cabling_was_told_and_it_lacks(told, number):
    rid, other = await _book(A, B, number=6), await _book(C, number=2)
    before = datetime(2026, 1, 2)
    async with Session() as db:
        await db.execute(update(Reservation).values(updated_at=before))
        await db.commit()
    found = await device_set_to_send(rid, told)
    assert (found.number, set(found.device_ids)) == (number, {A, B})
    row = await _row(rid)
    assert (row.device_set_number, row.updated_at.replace(tzinfo=None)) == (number, before)
    assert await _number(other) == 2


async def test_there_is_no_set_to_send_for_no_reservation():
    with pytest.raises(LookupError, match="Reservation not found"):
        await device_set_to_send(uuid.uuid4())


async def test_a_request_reads_through_its_own_session_and_ends_its_transaction():
    rid = await _book(A, number=6)
    async with Session() as db:
        with patch("app.services.fork_device_set.AsyncSessionLocal") as another:
            assert (await device_set_to_send(rid, 8, db)).number == 9
        another.assert_not_called()
        assert not db.in_transaction()
    assert await _number(rid) == 9


# --- the refusal ---


@pytest.mark.parametrize(
    ("resp", "told"),
    [
        (_refusal(7), 7),
        (_refusal(None), 0),
        (_refusal("7"), 0),
        (httpx.Response(409, json={"detail": "Fork is archived and cannot be edited"}), None),
        (httpx.Response(409, json={"detail": {"error": "fork_device_not_member"}}), None),
        (httpx.Response(409, json=["x"]), None),
        (httpx.Response(409, text="<html>"), None),
        (httpx.Response(200, json=_refusal(7).json()), None),
        (httpx.Response(503, json=_refusal(7).json()), None),
    ],
)
def test_only_a_refusal_of_the_number_names_one(resp, told):
    assert told_number(resp) == told


async def test_a_refused_call_is_sent_again_for_the_set_there_is_now():
    rid = await _book(A, B)
    sent = []

    async def send(devices: DeviceSet):
        sent.append((devices.number, set(devices.device_ids)))
        if len(sent) == 1:
            async with Session() as db:
                row = (await db.execute(select(Reservation))).scalar_one()
                row.replace_devices([A], {}, name_kept=True)
                await db.commit()
            return _refusal(2)
        return httpx.Response(200)

    resp, devices = await for_device_set(rid, send)
    assert (resp.status_code, devices.number) == (200, 2)
    assert sent == [(1, {A, B}), (2, {A})]


async def test_a_refusal_for_an_edit_that_never_committed_sends_the_same_set_past_it():
    rid = await _book(A, B)
    answers = [_refusal(3), httpx.Response(200)]
    sent = []

    async def send(devices: DeviceSet):
        sent.append((devices.number, set(devices.device_ids)))
        return answers.pop(0)

    await for_device_set(rid, send)
    assert sent == [(1, {A, B}), (4, {A, B})]
    assert await _number(rid) == 4


async def test_a_call_refused_each_time_is_given_up_and_no_answer_is_made_of_it():
    rid = await _book(A)
    send = AsyncMock(side_effect=lambda devices: _refusal(devices.number + 5))
    with pytest.raises(DeviceSetKeptChanging):
        await for_device_set(rid, send)
    assert send.await_count == DEVICE_SET_TRIES == 3


@pytest.mark.parametrize("answer", [None, httpx.Response(409, json={"detail": "x"})])
async def test_any_other_answer_ends_it(answer):
    rid = await _book(A)
    send = AsyncMock(return_value=answer)
    resp, _devices = await for_device_set(rid, send)
    assert (resp, send.await_count) == (answer, 1)


# --- the save ---

SAVED = {"fork_id": str(uuid.uuid4()), "version_number": 2, "released": [], "built": []}


def _save(client, rid):
    return client.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})


async def test_a_save_carries_the_set_and_its_number_and_is_sent_again_when_refused(client):
    rid = await _book(A, B, number=3)
    cabling = AsyncMock(side_effect=[_refusal(8), httpx.Response(200, json=SAVED)])
    with patch.object(routes, "_cabling_fork_call", new=cabling):
        resp = await _save(client, rid)
    assert (resp.status_code, resp.json()) == (200, SAVED)
    bodies = [call.kwargs["json_body"] for call in cabling.await_args_list]
    assert [b["device_set_number"] for b in bodies] == [3, 9]
    assert all(set(b["member_device_ids"]) == {str(A), str(B)} for b in bodies)


async def test_a_save_outrun_each_time_answers_503_and_that_nothing_was_stored(client):
    rid = await _book(A)
    # Cabling was told a higher one each time.
    numbers = iter(range(100, 1000, 100))
    cabling = AsyncMock(side_effect=lambda *_a, **_k: _refusal(next(numbers)))
    with patch.object(routes, "_cabling_fork_call", new=cabling):
        resp = await _save(client, rid)
    assert (resp.status_code, resp.json()) == (
        503,
        {
            "detail": {
                "error": FORK_DEVICE_SET_CHANGED_ERROR,
                "message": "The reservation's devices kept changing, so nothing was stored."
                " Try again.",
            }
        },
    )
    assert cabling.await_count == 3
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_a_save_is_not_sent_again_for_a_reservation_that_ended_meanwhile(client):
    rid = await _book(A)

    async def ends(*_args, **_kwargs):
        async with Session() as db:
            row = (await db.execute(select(Reservation))).scalar_one()
            row.status = ReservationStatus.COMPLETED
            await db.commit()
        return _refusal(5)

    cabling = AsyncMock(side_effect=ends)
    with patch.object(routes, "_cabling_fork_call", new=cabling):
        resp = await _save(client, rid)
    assert (resp.status_code, resp.json()) == (409, {"detail": routes.FORK_SAVE_REQUIRES_ACTIVE})
    assert cabling.await_count == 1


async def test_every_try_of_a_save_falls_under_its_one_time_limit(client, monkeypatch):
    rid = await _book(A)
    clock = {"now": 100.0}
    monkeypatch.setattr(routes.time, "monotonic", lambda: clock["now"])
    waits = []

    async def cabling(*_args, timeout, **_kwargs):
        waits.append(timeout - routes.FORK_WRITE_MARGIN_SECONDS)
        clock["now"] += 15
        return _refusal(10 * len(waits)) if len(waits) < 3 else httpx.Response(200, json=SAVED)

    with patch.object(routes, "_cabling_fork_call", new=cabling):
        await _save(client, rid)
    assert waits == [routes.FORK_SAVE_APPLY_SECONDS, routes.FORK_SAVE_APPLY_SECONDS - 15, 0.0]


# --- the create ---


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_create_refused_for_its_number_is_never_final(attempts):
    """It is a failed try, so the next one is made; the refusal is not one of the canvas
    (RES-FORK-2)."""
    rid = await _book(A, B)
    numbers = iter(range(100, 1000, 100))
    post = AsyncMock(side_effect=lambda *_a, **_k: _refusal(next(numbers)))
    with (
        patch(f"{SVC}.httpx.AsyncClient.post", new=post),
        patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
    ):
        made = await svc._create_reservation_fork_best_effort(rid, uuid.uuid4(), attempts=attempts)
    assert (made, post.await_count) == (False, 3 * attempts)
    assert not svc.is_fork_membership_refused(rid)
    assert (await _row(rid)).wiring_refusal_record is None


async def test_each_try_of_a_create_reads_the_set_anew():
    rid = await _book(A, B)
    bodies = []

    async def post(*_args, json, **_kwargs):
        bodies.append((json["device_set_number"], set(json["member_device_ids"])))
        if len(bodies) == 1:
            async with Session() as db:
                row = (await db.execute(select(Reservation))).scalar_one()
                row.add_devices([C], {})
                await db.commit()
            raise httpx.ConnectError("refused")
        return httpx.Response(201, json={"version_number": 1})

    with (
        patch(f"{SVC}.httpx.AsyncClient.post", new=AsyncMock(side_effect=post)),
        patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
    ):
        assert await svc._create_reservation_fork_best_effort(rid, uuid.uuid4()) is True
    assert bodies == [(1, {str(A), str(B)}), (2, {str(A), str(B), str(C)})]


async def test_every_call_of_one_try_of_a_create_falls_under_its_one_time_limit(monkeypatch):
    """An AI commit waits for its booking no longer than its tries may take (AI-COMMIT-12)."""
    rid = await _book(A)
    monkeypatch.setattr(svc, "_FORK_CREATE_TIMEOUT_SECONDS", 1.0)
    sent = []

    async def post(*_args, json, **_kwargs):
        sent.append(json["device_set_number"])
        if len(sent) == 1:
            return _refusal(5)
        await asyncio.Event().wait()

    with (
        patch(f"{SVC}.httpx.AsyncClient.post", new=AsyncMock(side_effect=post)),
        pytest.raises(UpstreamUnavailable, match="Failed to contact cabling service: TimeoutError"),
    ):
        async with asyncio.timeout(30):
            await svc._create_reservation_fork(rid, uuid.uuid4())
    assert sent == [1, 6]


# --- the edit ---


@pytest.fixture
def peers():
    async def fetch(ids, *_args, **_kwargs):
        return [
            {
                "id": str(d),
                "name": "d",
                "status": "AVAILABLE",
                "topology_type": "PHYSICAL",
                "template_id": str(uuid.uuid4()),
                "exclusive": True,
            }
            for d in ids
        ]

    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._fetch_devices_best_effort", new=fetch),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()),
    ):
        yield


async def _edit(rid, **data):
    async with Session() as db:
        return await svc.update_reservation(db, rid, OWNER, ReservationUpdate(**data), token="t")


@pytest.mark.usefixtures("edits_tell_cabling", "peers")
@pytest.mark.parametrize(
    ("status", "data", "number", "told"),
    [
        pytest.param(ACTIVE, {"device_ids": [A, B, C]}, 5, [5], id="active_adds"),
        pytest.param(ACTIVE, {"device_ids": [A]}, 5, [5], id="active_removes"),
        pytest.param(ACTIVE, {"device_ids": [A, C]}, 6, [6], id="active_swaps"),
        pytest.param(ACTIVE, {"device_ids": [B, A]}, 4, [], id="active_same_devices"),
        pytest.param(ACTIVE, {"purpose": "p"}, 4, [], id="active_other_field"),
        pytest.param(PENDING, {"device_ids": [A, C]}, 6, [], id="pending_swaps"),
    ],
)
async def test_an_edit_of_an_active_reservations_devices_tells_cabling_its_number(
    status, data, number, told
):
    """A PENDING reservation has no fork, and its first one is made for the set there is."""
    rid = await _book(A, B, status=status, number=4)
    cabling = AsyncMock(return_value=httpx.Response(204))
    with patch(f"{SVC}._cabling_fork_call", new=cabling):
        await _edit(rid, **data)
    assert await _number(rid) == number
    assert [(c.args, c.kwargs["json_body"]) for c in cabling.await_args_list] == [
        (("PUT", f"/internal/forks/{rid}/device-set"), {"device_set_number": n}) for n in told
    ]


@pytest.mark.usefixtures("edits_tell_cabling", "peers")
async def test_an_edit_takes_the_next_number_after_a_higher_one_cabling_was_told():
    rid = await _book(A, B, number=4)
    cabling = AsyncMock(side_effect=[_refusal(9), httpx.Response(204)])
    with patch(f"{SVC}._cabling_fork_call", new=cabling):
        await _edit(rid, device_ids=[A])
    sent = [c.kwargs["json_body"]["device_set_number"] for c in cabling.await_args_list]
    assert (sent, await _number(rid)) == ([5, 10], 10)


@pytest.mark.usefixtures("peers")
@pytest.mark.parametrize("status", [ACTIVE, PENDING])
async def test_an_edit_raises_the_committed_number_and_not_the_one_it_read_first(status):
    """A refused save may have raised it since."""
    rid = await _book(A, B, status=status, number=4)
    real = svc._assert_row_as_read

    async def raised_meanwhile(db, *args):
        await device_set_to_send(rid, 20)
        await real(db, *args)

    with patch(f"{SVC}._assert_row_as_read", new=raised_meanwhile):
        await _edit(rid, device_ids=[A])
    assert await _number(rid) == 22


@pytest.mark.usefixtures("peers")
async def test_an_edit_tells_cabling_after_its_last_check_and_keeps_nothing_when_it_fails():
    """So an edit that is refused for anything else tells nothing."""
    rid = await _book(A, B, number=4)
    steps = []

    def step(name):
        real = getattr(svc, name)

        async def call(*args, **kwargs):
            steps.append(name)
            return await real(*args, **kwargs)

        return patch(f"{SVC}.{name}", new=call)

    async def tell(_reservation):
        steps.append("tell")
        raise OSError

    with (
        step("_assert_row_as_read"),
        step("_claim_status_transition"),
        step("enqueue_event"),
        patch(f"{SVC}._tell_device_set", new=tell),
    ):
        async with Session() as db:
            data = ReservationUpdate(device_ids=[A], purpose="new")
            with pytest.raises(OSError):
                await svc.update_reservation(db, rid, OWNER, data, token="t")
            # Its locks are given up before the answer is made.
            assert not db.in_transaction()
    assert steps == ["_assert_row_as_read", "_claim_status_transition", "enqueue_event", "tell"]
    row = await _row(rid)
    assert (set(row.device_ids), row.device_set_number, row.purpose) == ({A, B}, 4, None)
    assert row.pending_fork_prune_device_ids is None
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0
