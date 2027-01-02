"""The signs of work the reservation consumer gives (issue #2584, DYN-SIGN-1 to
DYN-SIGN-4): what is staged in the outbox when a request for instances is taken up, makes
an instance, is put back, or ends; while any event goes on; and not once a step overran.

The first half drives `process_batch` with the real handler and ledger and a stubbed
recipe; the second drives `WorkSigns.carry` with a short interval. No sleep decides an
outcome there: each test waits for the signs it names."""

import asyncio
import json
import uuid
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.outbox import OutboxEvent
from app.services import nats_consumer, work_signs
from app.services.driver_sandbox import DRIVER_PIP_INSTALL_TIMEOUT_SECONDS
from app.services.dynamic_instance_service import (
    insert_or_get_creating,
    mark_active,
    mark_destroyed,
)
from app.services.wiring.upstream import PermanentEventError
from herd_common.provision_progress import (
    PROVISION_PROGRESS_SUBJECT,
    SIGN_EVERY_SECONDS,
    parse_provision_progress,
)
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.test_nats_consumer_dynamic import (
    CREATE_DRIVER_FAIL,
    CREATE_OK,
    HYPERVISOR_DATA,
    HYPERVISOR_ID,
    RES_ID,
    TEMPLATE_ID,
    TestSessionLocal,
    _create_patches,
    _db_session_factory,
    _event,
    _recipe_execute,
    _upstream,
    reservation_status,  # noqa: F401  (an autouse fixture)
    setup_db,  # noqa: F401  (an autouse fixture)
)

RESERVATION = uuid.UUID(RES_ID)
WIRING = json.dumps({"event": "reservation.updated", "reservation_id": RES_ID}).encode()


def _message(event, delivered=1):
    data = event if isinstance(event, bytes) else json.dumps(event).encode()
    return SimpleNamespace(
        data=data,
        metadata=SimpleNamespace(
            num_delivered=delivered, stream="S", sequence=SimpleNamespace(stream=1)
        ),
        ack=AsyncMock(),
        nak=AsyncMock(),
        in_progress=AsyncMock(),
    )


def _requests(count):
    return [{"id": str(uuid.uuid4()), "template_id": TEMPLATE_ID} for _ in range(count)]


async def _signs(sessions=TestSessionLocal):
    """(reservation, stage, made) of every staged sign, in order."""
    async with sessions() as db:
        rows = (await db.scalars(select(OutboxEvent))).all()
    signs = [parse_provision_progress(r.payload) for r in rows]
    assert {r.subject for r in rows} <= {PROVISION_PROGRESS_SUBJECT}
    return [
        (s.reservation_id, s.stage and s.stage.value, s.made)
        for s in sorted(signs, key=lambda s: s.occurred_at)
    ]


async def _deliver(message, *, create=CREATE_OK, reader=None):
    _, execute = _recipe_execute({"create_instance": create})
    devices = AsyncMock(side_effect=lambda *a, **k: {"id": str(uuid.uuid4())})
    real = nats_consumer.handle_reservation_event
    patches = [
        *_create_patches(execute)[:2],
        patch("app.services.nats_consumer._create_dynamic_device", new=devices),
        patch(
            "app.services.nats_consumer.handle_reservation_event",
            new=partial(real, reader=reader or _upstream()),
        ),
        patch("app.services.nats_consumer._post_provision_result", new=AsyncMock()),
        patch.object(nats_consumer, "WORK_SIGNS", work_signs.WorkSigns()),
    ]
    for p in patches:
        p.start()
    try:
        await nats_consumer.process_batch([message], AsyncMock(), _db_session_factory())
    finally:
        for p in reversed(patches):
            p.stop()


async def test_a_request_says_when_it_is_taken_up_each_instance_and_its_end():
    message = _message(_event(_requests(3)))
    await _deliver(message)
    message.ack.assert_awaited_once()
    assert await _signs() == [
        (RESERVATION, "making", 0),
        (RESERVATION, "making", 1),
        (RESERVATION, "making", 2),
        (RESERVATION, "making", 3),
        (RESERVATION, "finished", 3),
    ]


async def test_a_redelivery_counts_the_instances_made_before():
    requests = _requests(3)
    await _deliver(_message(_event(requests[:2])))
    before = len(await _signs())
    await _deliver(_message(_event(requests), delivered=2))
    assert await _signs() == (await _signs())[:before] + [
        (RESERVATION, "making", 2),
        (RESERVATION, "making", 3),
        (RESERVATION, "finished", 3),
    ]


@pytest.mark.parametrize(
    "delivered, stage, settled", [(1, "retrying", "nak"), (5, "gave_up", "ack")]
)
async def test_a_failed_create_is_put_back_until_the_last_delivery(delivered, stage, settled):
    message = _message(_event(), delivered=delivered)
    await _deliver(message, create=CREATE_DRIVER_FAIL)
    getattr(message, settled).assert_awaited_once()
    assert await _signs() == [(RESERVATION, "making", 0), (RESERVATION, stage, 0)]


async def test_a_request_that_ends_with_an_instance_not_made_says_so():
    message = _message(_event(_requests(2)))
    await _deliver(message, reader=_upstream(hypervisor=HYPERVISOR_DATA | {"enabled": False}))
    message.ack.assert_awaited_once()
    assert await _signs() == [(RESERVATION, "making", 0), (RESERVATION, "gave_up", 0)]


async def test_a_short_event_of_another_kind_gives_no_sign():
    message = _message(WIRING)
    with patch.object(nats_consumer, "process_reservation_message", new=AsyncMock()):
        await nats_consumer.process_batch([message], AsyncMock(), _db_session_factory())
    assert await _signs() == []


@pytest.mark.parametrize("retired_first", [False, True])
async def test_the_row_and_its_sign_are_one_transaction(retired_first):
    request_id = str(uuid.uuid4())
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, request_id, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    if retired_first:
        async with TestSessionLocal() as db:
            assert await mark_destroyed(db, request_id, instance_ref=None, device_id=None)
    commits = []
    async with TestSessionLocal() as db:
        real = db.commit

        async def counted():
            commits.append([type(row).__name__ for row in db.new])
            await real()

        db.commit = counted
        assert await mark_active(db, request_id, str(uuid.uuid4()), "vm-1") is not retired_first
    assert commits == [[] if retired_first else ["OutboxEvent"]]
    assert await _signs() == ([] if retired_first else [(RESERVATION, "making", 1)])


# --- WorkSigns.carry ----------------------------------------------------------

EVERY = 0.02


@pytest.fixture
async def sessions(tmp_path):
    """A database in a file: the signs are staged beside the work, and the in-memory one
    above is a single connection, where one session's close takes back what another has
    not committed yet."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/signs.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _readers_never_wait(connection, _record):
        # A write-ahead log: in SQLite's default mode a read can find the file locked by a
        # commit, for as long as a busy disk takes to sync it. Nothing here outlives a crash.
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=OFF")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _until(condition):
    async with asyncio.timeout(30):
        while not await condition():
            await asyncio.sleep(0.005)


def _at_least(sessions, count):
    async def enough():
        return len(await _signs(sessions)) >= count

    return enough


@pytest.mark.parametrize("names", [True, False])
async def test_work_that_goes_on_gives_a_sign_again_and_again(sessions, names):
    data = json.dumps(_event()).encode() if names else WIRING

    async def handle():
        await _until(_at_least(sessions, 4))
        return "ack"

    carrier = work_signs.WorkSigns(EVERY)
    assert await carrier.carry(data, sessions, handle) == "ack"
    signs = await _signs(sessions)
    goes_on = (RESERVATION, "making", 0) if names else (None, None, None)
    assert signs[:4] == [goes_on] * 4
    assert signs[-1] == ((RESERVATION, "finished", 0) if names else goes_on)


async def test_many_short_events_in_a_row_are_unbroken_work(sessions):
    carrier = work_signs.WorkSigns(0.2)
    handle = AsyncMock(return_value="ack")

    async def one_more():
        await carrier.carry(WIRING, sessions, handle)
        return len(await _signs(sessions)) >= 2

    await _until(one_more)
    assert set(await _signs(sessions)) == {(None, None, None)}


async def test_a_pause_ends_the_unbroken_work(sessions):
    """An event after a pause starts the count anew, whatever was due before."""
    carrier = work_signs.WorkSigns(3600)
    clock = SimpleNamespace(now=1000.0)
    with patch.object(work_signs, "monotonic", new=lambda: clock.now):
        for clock.now, due in [(1000.0, 4600.0), (1001.0, 4600.0), (9000.0, 12600.0)]:
            await carrier.carry(WIRING, sessions, AsyncMock(return_value="ack"))
            assert carrier._due == due


async def test_a_step_that_overruns_is_said_once_until_it_returns(sessions, monkeypatch):
    monkeypatch.setattr(work_signs, "BETWEEN_STEPS_SECONDS", 0.1)
    seen = {}

    async def handle():
        async def stalled():
            return (RESERVATION, "stalled", 0) in await _signs(sessions)

        await _until(stalled)
        seen["at the stall"] = len(await _signs(sessions))
        await asyncio.sleep(EVERY * 5)
        seen["later"] = len(await _signs(sessions))
        work_signs.allow(3600)
        await _until(_at_least(sessions, seen["later"] + 1))
        return "ack"

    await work_signs.WorkSigns(EVERY).carry(json.dumps(_event()).encode(), sessions, handle)
    assert seen["later"] == seen["at the stall"]
    stages = [stage for _, stage, _ in await _signs(sessions)]
    assert stages.count("stalled") == 1
    after = stages[stages.index("stalled") + 1 :]
    assert set(after[:-1]) == {"making"} and after[-1] == "finished"


async def test_a_second_step_that_overruns_is_said_too(sessions, monkeypatch):
    monkeypatch.setattr(work_signs, "BETWEEN_STEPS_SECONDS", 0)

    async def handle():
        for overrun in (1, 2):
            work_signs.allow(-1)

            async def said(overrun=overrun):
                stages = [stage for _, stage, _ in await _signs(sessions)]
                return stages.count("stalled") == overrun

            await _until(said)
            given = len(await _signs(sessions))
            work_signs.allow(3600)
            await _until(_at_least(sessions, given + 1))
        return "ack"

    carrier = work_signs.WorkSigns(EVERY)
    assert await carrier.carry(json.dumps(_event()).encode(), sessions, handle) == "ack"


async def test_another_event_that_overruns_gives_no_sign(sessions, monkeypatch):
    monkeypatch.setattr(work_signs, "BETWEEN_STEPS_SECONDS", -1)

    async def handle():
        await asyncio.sleep(EVERY * 5)
        return "ack"

    await work_signs.WorkSigns(EVERY).carry(WIRING, sessions, handle)
    assert await _signs(sessions) == []


@pytest.mark.parametrize("timeout, allowed", [(300, 300), (None, None)])
async def test_a_driver_call_may_take_its_own_timeout_and_the_install(sessions, timeout, allowed):
    ends = {}

    def note(name):
        work = work_signs._in_hand.get()
        ends[name] = work.step_ends_by

    async def handle():
        note("before")
        work = work_signs._in_hand.get()

        def execute(*args, **kwargs):
            ends["during"] = work.step_ends_by

        with patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute):
            await nats_consumer._run_sandbox("/tmp/d", "login", {}, timeout=timeout)
        note("after")
        return "ack"

    with patch.object(work_signs, "monotonic", new=lambda: 1000.0):
        await work_signs.WorkSigns().carry(WIRING, sessions, handle)
    allowed = allowed or nats_consumer.settings.execution_timeout_seconds
    between = work_signs.BETWEEN_STEPS_SECONDS
    assert ends == {
        "before": 1000 + between,
        "during": 1000 + allowed + DRIVER_PIP_INSTALL_TIMEOUT_SECONDS + between,
        "after": 1000 + between,
    }


async def test_a_driver_call_outside_the_consumer_gives_nothing(sessions):
    with patch("app.services.driver_sandbox.execute_driver_method", return_value="done"):
        assert await nats_consumer._run_sandbox("/tmp/d", "status", {}) == "done"
    work_signs.give_up()
    assert await _signs(sessions) == []


async def test_a_sign_that_cannot_be_staged_changes_nothing_about_the_work(caplog):
    class Down:
        def __init__(self):
            raise OSError("the database is away")

    handle = AsyncMock(return_value="ack")
    with caplog.at_level("WARNING"):
        assert (
            await work_signs.WorkSigns().carry(json.dumps(_event()).encode(), Down, handle) == "ack"
        )
    handle.assert_awaited_once()
    records = [
        r for r in caplog.records if r.__dict__.get("action") == "provision_progress_not_staged"
    ]
    assert len(records) == 2
    assert "the database is away" not in caplog.text


@pytest.mark.parametrize("error", [PermanentEventError("x"), asyncio.CancelledError()])
async def test_a_handler_that_raises_is_not_hidden_and_closes_nothing(sessions, error):
    tasks = asyncio.all_tasks()
    with pytest.raises(type(error)):
        await work_signs.WorkSigns().carry(
            json.dumps(_event()).encode(), sessions, AsyncMock(side_effect=error)
        )
    assert await _signs(sessions) == [(RESERVATION, "making", 0)]
    assert asyncio.all_tasks() == tasks
    assert work_signs._in_hand.get() is None


@pytest.mark.parametrize(
    "data", [b"\xff", b"[]", b"{}", b'{"event": "reservation.provision_requested"}']
)
async def test_a_message_that_names_no_request_is_carried_all_the_same(sessions, data):
    handle = AsyncMock(return_value="dlq")
    assert await work_signs.WorkSigns().carry(data, sessions, handle) == "dlq"
    assert await _signs(sessions) == []


def test_a_sign_is_given_often_enough_for_a_timeout_of_a_minute():
    assert SIGN_EVERY_SECONDS * 4 <= 60
