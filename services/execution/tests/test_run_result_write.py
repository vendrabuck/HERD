"""How a run's result is written once its driver call has ended (issue #2386, CFG-EXEC-24,
CFG-EXEC-25).

The space: the two row writers leave their session in no transaction; a status write moves
only an unfinished run; a result write that fails is made again on another connection, and
when it never succeeds, or the row is gone, the caller goes on with what the driver did and
the row is never recorded as failed. What the server does to a real connection is in
test_driver_call_connection_live_pg.py.
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.database import Base
from app.models.configure_lease import ConfigureLease
from app.models.driver_cache import DriverCache
from app.models.execution_run import ExecutionRun, RunInitiator
from app.services import execution_service as ex_service
from app.services import nats_consumer
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:")
Sessions = async_sessionmaker(engine, expire_on_commit=False)

DEVICE_ID, DRIVER_ID, USER_ID = (uuid.uuid4() for _ in range(3))
DEVICE = {"id": str(DEVICE_ID), "driver_id": str(DRIVER_ID), "connection_type": "Management"}
OUTPUT = {"answer": "the device's own"}
SECRET = "host 10.9.8.7 lost"
UNFINISHED = ["PENDING", "RUNNING"]
FINISHED = ["SUCCESS", "FAILED", "TIMEOUT"]


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    # Three tries at once: the wait after the third would end after the window.
    delays = (0, 0, ex_service.RESULT_WRITE_WINDOW_SECONDS)
    monkeypatch.setattr(ex_service, "RESULT_WRITE_DELAYS_SECONDS", delays)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with Sessions() as session:
        yield session


async def _new_run(db) -> ExecutionRun:
    return await ex_service.create_execution_run(
        db, DEVICE_ID, DRIVER_ID, "sha", "status", USER_ID, {}, initiator=RunInitiator.USER
    )


async def _stored() -> list[ExecutionRun]:
    async with Sessions() as s:
        return list((await s.execute(select(ExecutionRun))).scalars())


def _lose(monkeypatch, times: int | None):
    """The first `times` commits of any session fail as on a lost connection (None: every
    one, for good). Returns the commits asked for."""
    real, asked = AsyncSession.commit, []

    async def commit(self):
        asked.append(self)
        if times is None or len(asked) <= times:
            raise OperationalError("COMMIT", {}, Exception(SECRET))
        await real(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    return asked


def _logged(caplog, action):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


# --- the row writers read nothing after their commit ---------------------------------


async def test_a_new_run_is_whole_with_no_read_after_its_commit(db):
    """A column left out of the writer would need a read to be answered, outside any
    await: the reason the writer once read the row again."""
    run = await _new_run(db)
    assert not db.in_transaction()
    assert inspect(run).unloaded == set()


@pytest.mark.parametrize("before", UNFINISHED)
async def test_an_unfinished_run_moves_and_the_session_is_free(db, before):
    run = await _new_run(db)
    await ex_service.update_execution_run(db, run, before)
    done_at = datetime.now(timezone.utc)
    moved = await ex_service.update_execution_run(
        db, run, "SUCCESS", output="o", completed_at=done_at, duration_ms=3
    )
    assert not db.in_transaction()
    assert not db.dirty
    [stored] = await _stored()
    for row in (moved, stored):
        assert (row.status, row.output, row.error, row.duration_ms) == ("SUCCESS", "o", None, 3)
        assert row.completed_at.replace(tzinfo=timezone.utc) == done_at


@pytest.mark.parametrize("wanted", ["RUNNING", "SUCCESS", "FAILED"])
@pytest.mark.parametrize("ended", FINISHED)
async def test_a_run_that_ended_keeps_its_outcome(db, caplog, ended, wanted):
    run = await _new_run(db)
    async with Sessions() as other:
        await other.execute(update(ExecutionRun).values(status=ended, error="theirs"))
        await other.commit()
    answer = await ex_service.update_execution_run(db, run, wanted, error="mine", output="mine")
    [stored] = await _stored()
    for row in (answer, stored):
        assert (row.status, row.error, row.output) == (ended, "theirs", None)
    assert not db.in_transaction()
    [line] = _logged(caplog, "run_already_finished")
    assert line.run_id == str(run.id)


async def test_a_status_write_changes_no_other_run(db):
    run, other = await _new_run(db), await _new_run(db)
    await ex_service.update_execution_run(db, run, "SUCCESS")
    assert {r.id: r.status for r in await _stored()} == {run.id: "SUCCESS", other.id: "PENDING"}


# --- the result of a call that ended -------------------------------------------------


async def test_a_result_write_that_fails_is_made_again(db, monkeypatch):
    run = await _new_run(db)
    asked = _lose(monkeypatch, 2)
    answer = await ex_service.store_run_result(db, run, "SUCCESS", output="o")
    assert len(asked) == 3
    [stored] = await _stored()
    assert (stored.status, stored.output) == (answer.status, answer.output) == ("SUCCESS", "o")


class _ClockLoop(asyncio.SelectorEventLoop):
    """An event loop on a clock of its own: when nothing is ready it moves the clock to the
    next timer instead of waiting, so a minute passes at once and to the exact second."""

    def __init__(self):
        super().__init__()
        self._now = 0.0
        ready = self._selector.select

        def select(timeout=None):
            events = ready(0)
            if not events and timeout:
                self._now += timeout
            return events

        self._selector.select = select

    def time(self) -> float:
        return self._now


# How each try ends, and the seconds at which the tries begin and the trying ends.
SCHEDULES = {
    "fails_at_once": (0, [0, 0, 0.5, 1.5, 3.5, 7.5, 15.5, 23.5, 31.5, 39.5, 47.5, 55.5], 55.5),
    # The next one would begin at 60, with no time left.
    "fails_slowly": (1.25, [0, 1.25, 3, 5.25, 8.5, 13.75, 23, 32.25, 41.5, 50.75], 52),
    "hangs": (3600, [0, 20, 40.5], 60),
}


THE_DELAYS = ex_service.RESULT_WRITE_DELAYS_SECONDS  # what `setup_db` replaces


def _on_the_products_schedule(monkeypatch, write, **session):
    """`store_run_result` with `write` as each try and the delays the product has."""
    monkeypatch.setattr(ex_service, "RESULT_WRITE_DELAYS_SECONDS", THE_DELAYS)
    monkeypatch.setattr(ex_service, "update_execution_run", write)
    db = MagicMock(**{"rollback": AsyncMock()} | session)
    return ex_service.store_run_result(db, ExecutionRun(id=uuid.uuid4()), "SUCCESS")


@pytest.mark.parametrize("takes, begins, ends", SCHEDULES.values(), ids=SCHEDULES)
def test_a_result_is_tried_for_the_whole_window_and_no_longer(monkeypatch, takes, begins, ends):
    """A try that fails at once does not shorten the trying, and one that hangs neither
    lengthens it nor uses it up."""
    began = []

    async def write(*args, **fields):
        began.append(asyncio.get_running_loop().time())
        await asyncio.sleep(takes)
        raise OperationalError("UPDATE", {}, Exception(SECRET))

    async def store():
        answer = await _on_the_products_schedule(monkeypatch, write)
        return answer.status, asyncio.get_running_loop().time()

    with asyncio.Runner(loop_factory=_ClockLoop) as runner:
        assert runner.run(store()) == ("SUCCESS", ends)
    assert began == begins


def test_a_rollback_that_hangs_is_cut_with_its_try(monkeypatch):
    """The database refused the write after a while and the line went silent before the
    rollback: the rollback has what is left of its try's time and no time of its own, the
    connection is dropped, and the next try begins as after a write that hung."""
    began, dropped = [], AsyncMock()

    async def write(*args, **fields):
        began.append(asyncio.get_running_loop().time())
        await asyncio.sleep(5)
        raise OperationalError("UPDATE", {}, Exception(SECRET))

    async def store():
        silent = {"rollback": lambda: asyncio.sleep(3600), "invalidate": dropped}
        await _on_the_products_schedule(monkeypatch, write, **silent)
        return asyncio.get_running_loop().time()

    with asyncio.Runner(loop_factory=_ClockLoop) as runner:
        assert runner.run(store()) == 60
    assert began == SCHEDULES["hangs"][1]
    assert dropped.await_count == len(began)


def test_a_message_stays_claimed_while_its_result_is_tried_for(monkeypatch):
    """The whole window is longer than JetStream waits for a sign of life: without one the
    event would be delivered again, and its driver called again, beside this delivery."""
    settled, alive = [], []

    async def handler(*args, **kwargs):
        write = AsyncMock(side_effect=OperationalError("UPDATE", {}, Exception(SECRET)))
        await _on_the_products_schedule(monkeypatch, write)
        assert write.await_count == len(SCHEDULES["fails_at_once"][1])

    async def in_progress():
        alive.append(asyncio.get_running_loop().time())

    msg = SimpleNamespace(
        data=b"{}",
        metadata=SimpleNamespace(num_delivered=1),
        in_progress=in_progress,
        ack=AsyncMock(side_effect=lambda: settled.append("ack")),
        nak=AsyncMock(side_effect=lambda **kwargs: settled.append("nak")),
    )
    monkeypatch.setattr(nats_consumer, "_verify_reservation_event", AsyncMock(return_value=None))
    monkeypatch.setattr(nats_consumer, "handle_reservation_event", handler)
    with asyncio.Runner(loop_factory=_ClockLoop) as runner:
        runner.run(nats_consumer.process_batch([msg], None, Sessions))
    assert settled == ["ack"]
    signs = [0, *alive, ex_service.RESULT_WRITE_WINDOW_SECONDS]
    waits = [later - sooner for sooner, later in pairwise(signs)]
    assert max(waits) < nats_consumer.NATS_ACK_WAIT_SECONDS < sum(waits)


@pytest.mark.parametrize("status", ["SUCCESS", "FAILED"])
async def test_a_result_that_cannot_be_stored_is_answered_and_the_row_stays_unfinished(
    db, monkeypatch, caplog, status
):
    run = await _new_run(db)
    with monkeypatch.context() as lost:
        _lose(lost, None)
        answer = await ex_service.store_run_result(db, run, status, output="o", error="e")
    assert (answer.id, answer.status, answer.output, answer.error) == (run.id, status, "o", "e")
    assert answer.device_id == DEVICE_ID  # a loaded row, readable with no database
    [stored] = await _stored()
    assert (stored.status, stored.output, stored.error) == ("PENDING", None, None)
    [line] = _logged(caplog, "run_result_not_stored")
    assert (line.run_id, line.error_class) == (str(run.id), "OperationalError")
    assert all(SECRET not in repr(vars(record)) for record in caplog.records)
    # The session serves the caller's next step.
    assert (await _new_run(db)).status == "PENDING"


async def test_a_result_whose_row_is_gone_is_answered_at_once(db, monkeypatch, caplog):
    run = await _new_run(db)
    async with Sessions() as other:
        await other.execute(delete(ExecutionRun))
        await other.commit()
    waited = AsyncMock()
    monkeypatch.setattr(ex_service.asyncio, "sleep", waited)
    answer = await ex_service.store_run_result(db, run, "SUCCESS", output="o")
    assert (answer.status, answer.output) == ("SUCCESS", "o")
    assert await _stored() == []
    assert waited.await_count == 0
    [line] = _logged(caplog, "run_result_not_stored")
    assert line.error_class == "RunRowGone"


async def test_a_write_that_landed_and_lost_its_answer_is_not_made_twice(db, monkeypatch):
    """The commit reached the database and the connection died before it said so."""
    run = await _new_run(db)
    real, asked = AsyncSession.commit, []

    async def commit(self):
        await real(self)
        asked.append(self)
        if len(asked) == 1:
            raise OperationalError("COMMIT", {}, Exception(SECRET))

    monkeypatch.setattr(AsyncSession, "commit", commit)
    answer = await ex_service.store_run_result(db, run, "SUCCESS", output="o")
    [stored] = await _stored()
    assert (stored.status, stored.output) == (answer.status, answer.output) == ("SUCCESS", "o")


async def test_a_session_that_cannot_be_rolled_back_drops_its_connection(db, monkeypatch):
    run = await _new_run(db)
    dropped = AsyncMock(side_effect=db.invalidate)
    monkeypatch.setattr(db, "rollback", AsyncMock(side_effect=RuntimeError("gone")))
    monkeypatch.setattr(db, "invalidate", dropped)
    in_time = asyncio.get_running_loop().time() + 60
    await ex_service._forget_failed_write(db, run, in_time)
    dropped.assert_awaited_once_with()
    assert run.status == "PENDING"


@pytest.mark.parametrize("during", ["write", "rollback"])
async def test_a_cancelled_result_write_stays_cancelled(db, monkeypatch, during):
    run = await _new_run(db)
    lost = OperationalError("UPDATE", {}, Exception(SECRET))
    write = AsyncMock(side_effect=asyncio.CancelledError if during == "write" else lost)
    monkeypatch.setattr(ex_service, "update_execution_run", write)
    monkeypatch.setattr(db, "rollback", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await ex_service.store_run_result(db, run, "SUCCESS")
    assert write.await_count == 1


# --- a whole run ---------------------------------------------------------------------


@pytest.fixture
def driver(monkeypatch):
    """The driver's child, replaced. `then` runs in the worker thread as it returns."""

    class Driver:
        calls = 0
        result = {"success": True, "output": OUTPUT, "duration_ms": 7}

        def then(self):
            pass

        def __call__(self, **kwargs):
            self.calls += 1
            self.then()
            return self.result

    fake = Driver()
    monkeypatch.setattr(ex_service, "execute_driver_method", fake)
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    return fake


async def _execute(db, action="status", **kwargs):
    return await ex_service.run_driver_action(
        db, DEVICE, {"sections": []}, action, USER_ID, initiator=RunInitiator.USER, **kwargs
    )


@pytest.mark.parametrize(
    "result, outcome",
    [
        ({"success": True, "output": OUTPUT, "duration_ms": 7}, ("SUCCESS", None)),
        ({"success": False, "error": "refused", "duration_ms": 7}, ("FAILED", "refused")),
        (
            {"success": False, "error": "Execution timed out after 30s", "duration_ms": 7},
            ("TIMEOUT", "Execution timed out after 30s"),
        ),
    ],
    ids=["success", "failed", "timeout"],
)
@pytest.mark.parametrize("action, kwargs", [("status", {}), ("configure", {"method_kwargs": {}})])
async def test_a_database_lost_for_good_during_the_call_never_changes_what_the_driver_did(
    db, monkeypatch, driver, result, outcome, action, kwargs
):
    """The caller is answered with the driver's result and the row stays RUNNING: neither
    `execution failed: ...` nor an outcome the driver did not have is ever stored."""
    driver.result = {**result, "transcript": [{"command": "show version"}]}
    with monkeypatch.context() as lost:
        driver.then = lambda: _lose(lost, None)
        answer = await _execute(db, action, **kwargs)
    assert driver.calls == 1
    assert (answer.status, answer.error) == outcome
    [stored] = await _stored()
    assert (stored.status, stored.error, stored.output) == ("RUNNING", None, None)


async def test_a_transcript_that_cannot_be_stored_costs_the_result_nothing(db, monkeypatch, driver):
    """The transcript is written first: the connection lost on it is no reason not to
    store the result, and the device is free after."""
    driver.result = {**driver.result, "transcript": [{"command": "show version"}]}
    with monkeypatch.context() as lost:
        driver.then = lambda: _lose(lost, 1)
        answer = await _execute(db, "configure", method_kwargs={})
    [stored] = await _stored()
    assert (answer.status, stored.status) == ("SUCCESS", "SUCCESS")
    assert json.loads(stored.output) == OUTPUT
    async with Sessions() as s:
        assert (await s.execute(select(ConfigureLease))).all() == []


def test_a_transcript_write_that_hangs_is_cut_after_twenty_seconds(monkeypatch, caplog):
    """The result waits behind it, so it has the time of one try and no more."""

    async def store():
        run = ExecutionRun(id=uuid.uuid4())
        await ex_service._store_transcript(MagicMock(), run, [{"command": "show version"}])
        return asyncio.get_running_loop().time()

    monkeypatch.setattr(ex_service, "insert_command_log", lambda *args: asyncio.sleep(3600))
    with asyncio.Runner(loop_factory=_ClockLoop) as runner:
        assert runner.run(store()) == 20
    assert [getattr(record, "error_class", None) for record in caplog.records] == ["TimeoutError"]


@pytest.mark.parametrize("change", ["finished", "removed"])
async def test_a_run_that_is_no_longer_there_to_run_starts_no_driver(
    db, monkeypatch, driver, change
):
    """Changed between its row and its call: nothing was sent, so nothing is claimed."""

    async def meanwhile(*args):
        async with Sessions() as other:
            theirs = update(ExecutionRun).values(status="FAILED", error="theirs")
            await other.execute(theirs if change == "finished" else delete(ExecutionRun))
            await other.commit()
        return {}

    monkeypatch.setattr(ex_service, "get_driver_metadata", meanwhile)
    if change == "finished":
        answer = await _execute(db)
        assert (answer.status, answer.error) == ("FAILED", "theirs")
    else:
        with pytest.raises(ex_service.RunRowGone):
            await _execute(db)
    assert driver.calls == 0


async def test_a_connection_lost_right_before_the_call_starts_no_driver(db, monkeypatch, driver):
    """The last read before a configure could not be ended: the run fails, and says so,
    with nothing sent."""
    real = ex_service.configure_lease.latest_start

    async def lost(*args):
        _lose(monkeypatch, 1)
        return await real(*args)

    monkeypatch.setattr(ex_service.configure_lease, "latest_start", lost)
    answer = await _execute(db, "configure", method_kwargs={})
    assert (answer.status, answer.error) == ("FAILED", "execution failed: OperationalError")
    assert driver.calls == 0


async def test_a_write_the_database_refused_before_the_call_ends_the_run(db, monkeypatch, driver):
    """A refused flush leaves the session unusable until it is rolled back: the run is stored
    as failed all the same."""

    async def refused(session, *args):
        session.add(DriverCache(driver_id=None))
        await session.flush()

    monkeypatch.setattr(ex_service.configure_lease, "latest_start", refused)
    answer = await _execute(db, "configure", method_kwargs={})
    assert (answer.status, answer.error) == ("FAILED", "execution failed: IntegrityError")
    [stored] = await _stored()
    assert (stored.status, stored.error) == (answer.status, answer.error)
    assert driver.calls == 0 and not db.in_transaction()


async def test_a_run_an_exception_ended_leaves_its_session_free(db, monkeypatch, driver, caplog):
    def broken():
        raise RuntimeError(SECRET)

    driver.then = broken
    with caplog.at_level(logging.ERROR):
        answer = await _execute(db)
    assert (answer.status, answer.error) == ("FAILED", "execution failed: RuntimeError")
    assert not db.in_transaction()
