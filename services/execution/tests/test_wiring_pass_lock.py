"""The wiring pass slot's guards (issue #2115, WIRE-LAG-4).

Invariant: a pass that no longer holds its pass lock never drives a device and never
stamps; both locks of the slot, and the running check, are one per reservation whatever
form its id arrives in; the lock takes no connection of the service's pool.

- Canonical keying: an upper-case, an unhyphenated, and a braced form of one id meet
  the same in-process lock, the same running check, and the same advisory key; an id
  that is not a UUID takes no lock, and the consumer's handler ignores its event the way
  it ignores a missing id.
- The lock's connection: on Postgres the slot takes its advisory lock on a connection
  of its own (`dedicated_connection`, given the session's engine), never on a pooled
  connection of the session, and the session is closed before the lock is taken.
- The held check: the pass asks `ensure_held` before L1, before L2, before L3, and
  right before its stamp, in that order, on both the full-reconcile and the carried-
  delta path; a loss found at any of them stops the pass there, with no later layer
  run and no stamp. `ensure_held` itself: held, not held, a read that raises (a gone
  backend), a read with no answer within its bound (counted lost, and inside the pass
  nothing is driven or stamped after it), a cancellation from outside during the read
  (still a cancellation), a slot that was never held.
- What a loss does upstream: the consumer naks the event; the sweep counts it failed.

The live-Postgres half (a terminated lock backend, a 2 + 0 pool, the close and the
invalidate) is in `test_wiring_lag_sweep_live_pg.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.database import Base
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import l1_assignment_service, nats_consumer
from app.services.nats_consumer import (
    WIRING_PASS_APPLIED,
    WIRING_PASS_IGNORED,
    WIRING_PASS_LOCK_PREFIX,
    WiringPassLockLost,
    WiringPassSlot,
    handle_wiring_changed,
    process_reservation_message,
    wiring_pass_running,
    wiring_pass_slot,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

CANONICAL = "8f0c1a52-3b9d-4e7a-9c11-2d5e6f708192"
FORMS = [
    CANONICAL,
    CANONICAL.upper(),
    CANONICAL.replace("-", ""),
    "{" + CANONICAL.upper() + "}",
    uuid.UUID(CANONICAL),
]
NOT_UUIDS = ["not-a-uuid", "", "8f0c1a52-3b9d-4e7a-9c11", "8f0c1a52-3b9d-4e7a-9c11-2d5e6f70819z"]


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _sessions():
    return TestSessionLocal()


# --- canonical keying ------------------------------------------------------------------


@pytest.mark.parametrize("form", FORMS, ids=["canonical", "upper", "plain", "braced", "uuid"])
async def test_every_form_of_one_id_meets_the_same_in_process_lock_and_running_check(form):
    canonical_lock = nats_consumer._wiring_pass_lock(CANONICAL)
    assert nats_consumer._wiring_pass_lock(form) is canonical_lock
    async with canonical_lock:
        assert wiring_pass_running(form) is True
    assert wiring_pass_running(form) is False
    async with nats_consumer._wiring_pass_lock(form):
        assert wiring_pass_running(CANONICAL) is True


@pytest.mark.parametrize("bad", NOT_UUIDS)
async def test_an_id_that_is_not_a_uuid_takes_no_lock(bad):
    before = dict(nats_consumer._WIRING_PASS_LOCKS)
    with pytest.raises(ValueError):
        async with wiring_pass_slot(_sessions, bad, wait=False):
            pytest.fail("the slot was entered")
    with pytest.raises(ValueError):
        nats_consumer._wiring_pass_lock(bad)
    assert wiring_pass_running(bad) is False
    assert dict(nats_consumer._WIRING_PASS_LOCKS) == before


class _PgSession:
    """A session whose engine says Postgres; records whether a pooled connection of
    the session was asked for and when the session closed."""

    def __init__(self, events):
        self.events = events
        self.bind = MagicMock()
        self.bind.dialect.name = "postgresql"

    async def connection(self, *args, **kwargs):
        self.events.append("pooled-connection")
        raise AssertionError("the pass lock took a pooled connection")


class _PgLock:
    """Stands in for the Postgres side: `dedicated_connection` and the lock calls."""

    def __init__(self, *, try_answer=True):
        self.events: list = []
        self.engines: list = []
        self.try_answer = try_answer
        self.conn = object()

    def factory(self):
        events = self.events

        @contextlib.asynccontextmanager
        async def _session():
            session = _PgSession(events)
            events.append("session-open")
            try:
                yield session
            finally:
                events.append("session-closed")

        return _session

    @contextlib.asynccontextmanager
    async def dedicated(self, engine):
        self.engines.append(engine)
        self.events.append("dedicated-open")
        yield self.conn
        self.events.append("dedicated-closed")

    async def lock(self, conn, key):
        assert conn is self.conn
        self.events.append(("lock", key))

    async def try_lock(self, conn, key):
        assert conn is self.conn
        self.events.append(("try_lock", key))
        return self.try_answer

    async def unlock(self, conn, key):
        assert conn is self.conn
        self.events.append(("unlock", key))

    @contextlib.contextmanager
    def patched(self):
        with (
            patch.object(nats_consumer, "dedicated_connection", new=self.dedicated),
            patch.object(nats_consumer, "session_lock", new=self.lock),
            patch.object(nats_consumer, "session_try_lock", new=self.try_lock),
            patch.object(nats_consumer, "session_unlock", new=self.unlock),
        ):
            yield


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("form", FORMS, ids=["canonical", "upper", "plain", "braced", "uuid"])
async def test_every_form_of_one_id_takes_the_same_advisory_key(form, wait):
    pg = _PgLock()
    with pg.patched():
        async with wiring_pass_slot(pg.factory(), form, wait=wait) as slot:
            assert slot.held is True
    key = f"{WIRING_PASS_LOCK_PREFIX}{CANONICAL}"
    assert ("lock" if wait else "try_lock", key) in pg.events
    assert ("unlock", key) in pg.events


@pytest.mark.parametrize("wait", [True, False])
async def test_the_lock_is_taken_on_a_dedicated_connection_never_a_pooled_one(wait):
    """The session is used only to learn the engine, and is closed before the lock's
    connection opens: the pass holds no connection of the pool for its lock."""
    pg = _PgLock()
    with pg.patched():
        async with wiring_pass_slot(pg.factory(), CANONICAL, wait=wait) as slot:
            pg.events.append("pass")
            assert slot.held is True
    key = f"{WIRING_PASS_LOCK_PREFIX}{CANONICAL}"
    assert pg.events == [
        "session-open",
        "session-closed",
        "dedicated-open",
        ("lock" if wait else "try_lock", key),
        "pass",
        ("unlock", key),
        "dedicated-closed",
    ]
    assert len(pg.engines) == 1 and pg.engines[0].dialect.name == "postgresql"


async def test_a_refused_try_lock_yields_a_slot_not_held_and_closes_its_connection():
    pg = _PgLock(try_answer=False)
    with pg.patched():
        async with wiring_pass_slot(pg.factory(), CANONICAL, wait=False) as slot:
            assert slot.held is False
    assert pg.events[-1] == "dedicated-closed"
    assert not any(isinstance(e, tuple) and e[0] == "unlock" for e in pg.events)


@pytest.mark.parametrize("form", FORMS[1:], ids=["upper", "plain", "braced", "uuid"])
async def test_the_handler_runs_its_pass_under_the_canonical_id(form):
    seen = []

    @contextlib.asynccontextmanager
    async def _slot(_get_db_session, reservation_id, *, wait):
        seen.append(("slot", reservation_id))
        yield WiringPassSlot(True)

    async def _pass(reservation_id, *args, slot):
        seen.append(("pass", reservation_id))
        return WIRING_PASS_APPLIED

    with (
        patch.object(nats_consumer, "wiring_pass_slot", new=_slot),
        patch.object(nats_consumer, "_apply_wiring_changed", new=_pass),
    ):
        outcome = await handle_wiring_changed({"reservation_id": form, "fork_version": 2}, None)
    assert outcome == WIRING_PASS_APPLIED
    assert seen == [("slot", CANONICAL), ("pass", CANONICAL)]


@pytest.mark.parametrize("bad", [*NOT_UUIDS, 17, ["x"]])
async def test_the_handler_ignores_an_event_whose_id_is_not_a_uuid(bad, caplog):
    slot, handler = MagicMock(), AsyncMock()
    with (
        patch.object(nats_consumer, "wiring_pass_slot", new=slot),
        patch.object(nats_consumer, "_apply_wiring_changed", new=handler),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        outcome = await handle_wiring_changed({"reservation_id": bad, "fork_version": 2}, None)
    assert outcome == WIRING_PASS_IGNORED
    slot.assert_not_called()
    handler.assert_not_awaited()
    assert [r.getMessage() for r in caplog.records] == [
        "wiring_changed event reservation_id is not a UUID; ignoring"
    ]


# --- ensure_held -------------------------------------------------------------------------


async def test_ensure_held_passes_while_the_backend_holds_the_lock():
    held = AsyncMock(return_value=True)
    with patch.object(nats_consumer, "session_lock_held", new=held):
        await WiringPassSlot(True, "conn", "key").ensure_held(CANONICAL, "l1")
    held.assert_awaited_once_with("conn", "key")


async def test_ensure_held_raises_and_logs_when_the_lock_is_not_held(caplog):
    with (
        patch.object(nats_consumer, "session_lock_held", new=AsyncMock(return_value=False)),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
        pytest.raises(WiringPassLockLost, match="^l2$"),
    ):
        await WiringPassSlot(True, "conn", "key").ensure_held(CANONICAL, "l2")
    [record] = caplog.records
    assert (record.action, record.reservation_id, record.step, record.error_class) == (
        "wiring_pass_lock_lost",
        CANONICAL,
        "l2",
        None,
    )


async def test_ensure_held_counts_a_read_that_raises_as_lost_and_logs_its_class_only(caplog):
    gone = AsyncMock(side_effect=ConnectionError("connection was closed secret text"))
    with (
        patch.object(nats_consumer, "session_lock_held", new=gone),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
        pytest.raises(WiringPassLockLost),
    ):
        await WiringPassSlot(True, "conn", "key").ensure_held(CANONICAL, "stamp")
    [record] = caplog.records
    assert (record.step, record.error_class) == ("stamp", "ConnectionError")
    assert "secret" not in caplog.text


def _read_that_never_answers(started: asyncio.Event):
    """A held read that waits forever (a database that stopped answering)."""

    async def _read(conn, key):
        started.set()
        await asyncio.Event().wait()

    return _read


async def test_ensure_held_counts_a_read_with_no_answer_within_its_bound_as_lost(caplog):
    """The bound is 5 seconds; here it is shortened so no test waits for it. The outer
    10 second timeout only stops a hang: without the bound the read never ends."""
    assert nats_consumer.WIRING_PASS_HELD_READ_DEADLINE_SECONDS == 5
    started = asyncio.Event()
    with (
        patch.object(nats_consumer, "WIRING_PASS_HELD_READ_DEADLINE_SECONDS", 0.05),
        patch.object(nats_consumer, "session_lock_held", new=_read_that_never_answers(started)),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
        pytest.raises(WiringPassLockLost, match="^l3$"),
    ):
        async with asyncio.timeout(10):
            await WiringPassSlot(True, "conn", "key").ensure_held(CANONICAL, "l3")
    assert started.is_set()
    [record] = caplog.records
    assert (record.action, record.step, record.error_class) == (
        "wiring_pass_lock_lost",
        "l3",
        "TimeoutError",
    )


async def test_a_cancellation_from_outside_during_the_held_read_stays_a_cancellation(caplog):
    """The bound turns only its own deadline into a loss: a pass cancelled while its
    read waits (a shutdown) is cancelled, not counted lost, and logs nothing."""
    started = asyncio.Event()
    with (
        patch.object(nats_consumer, "session_lock_held", new=_read_that_never_answers(started)),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        task = asyncio.create_task(WiringPassSlot(True, "conn", "key").ensure_held(CANONICAL, "l1"))
        async with asyncio.timeout(10):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert caplog.records == []


@pytest.mark.parametrize("carried", [False, True], ids=["full-reconcile", "carried-delta"])
@pytest.mark.parametrize("hang_at", ["l1", "l2", "l3", "stamp"])
async def test_a_pass_whose_held_read_never_answers_drives_and_stamps_nothing_after_it(
    hang_at, carried
):
    """The real `ensure_held` inside the pass: every check before `hang_at` answers held,
    the one at `hang_at` never answers; the pass stops there after the bound, with no
    later layer driven and no stamp."""
    if carried:
        async with TestSessionLocal() as s:
            s.add(
                ReservationWiringState(
                    reservation_id=uuid.UUID(CANONICAL), last_applied_fork_version=1
                )
            )
            await s.commit()
    order: list = []
    started = asyncio.Event()
    hang = _read_that_never_answers(started)

    class _Slot(WiringPassSlot):
        async def ensure_held(self, reservation_id, step):
            order.append(("check", step))
            self._step = step
            await super().ensure_held(reservation_id, step)

    slot = _Slot(True, "conn", "key")

    async def _read(conn, key):
        if slot._step == hang_at:
            await hang(conn, key)
        return True

    reader = StubUpstreamReader(
        devices=always(None),
        templates=always(None),
        fork_intents=always([]),
        protected_ports=always(()),
    )
    released, built = ([], []) if carried else (None, None)
    with (
        _layers(order),
        patch.object(nats_consumer, "WIRING_PASS_HELD_READ_DEADLINE_SECONDS", 0.05),
        patch.object(nats_consumer, "session_lock_held", new=_read),
        pytest.raises(WiringPassLockLost, match=f"^{hang_at}$"),
    ):
        async with asyncio.timeout(10):
            await nats_consumer._apply_wiring_changed(
                CANONICAL, 2, released, built, _sessions, reader, slot=slot
            )
    assert started.is_set()
    stop = FULL.index(f"check {hang_at}")
    assert _flat(order) == FULL[: stop + 1], "nothing after the read that did not answer"
    assert "stamp" not in order
    async with TestSessionLocal() as s:
        state = await s.get(ReservationWiringState, uuid.UUID(CANONICAL))
    assert (state.last_applied_fork_version if state else None) == (1 if carried else None)


async def test_ensure_held_reads_nothing_without_a_lock_connection():
    held = AsyncMock()
    with patch.object(nats_consumer, "session_lock_held", new=held):
        await WiringPassSlot(True).ensure_held(CANONICAL, "l1")
        with pytest.raises(WiringPassLockLost):
            await WiringPassSlot(False).ensure_held(CANONICAL, "l1")
    held.assert_not_awaited()


# --- the held check inside the pass ------------------------------------------------------


class _CheckingSlot:
    """A held slot that records each check into `order` and loses the lock at
    `lose_at` (that check raises, as a lost lock does)."""

    held = True

    def __init__(self, order, lose_at=None):
        self.order = order
        self.lose_at = lose_at

    async def ensure_held(self, reservation_id, step):
        assert reservation_id == CANONICAL
        self.order.append(("check", step))
        if step == self.lose_at:
            raise WiringPassLockLost(step)


@contextlib.contextmanager
def _layers(order):
    """The pass's three layers and its stamp, replaced by recorders."""

    def _rec(name):
        async def _call(*args, **kwargs):
            order.append(name)

        return _call

    with (
        patch.object(nats_consumer, "_apply_wiring_pairs", new=_rec("l1-drive")),
        patch.object(nats_consumer, "_reconcile_l2_memberships", new=_rec("l2-drive")),
        patch.object(nats_consumer, "_reconcile_l3_adjacency", new=_rec("l3-drive")),
        patch.object(l1_assignment_service, "stamp_last_applied", new=_rec("stamp")),
    ):
        yield


FULL = ["check l1", "l1-drive", "check l2", "l2-drive", "check l3", "l3-drive", "check stamp"]


def _flat(order):
    return [f"check {e[1]}" if isinstance(e, tuple) else e for e in order]


async def _run_pass(order, lose_at, *, carried):
    reader = StubUpstreamReader(
        devices=always(None),
        templates=always(None),
        fork_intents=always([]),
        protected_ports=always(()),
    )
    released, built = ([], []) if carried else (None, None)
    with _layers(order):
        return await nats_consumer._apply_wiring_changed(
            CANONICAL, 2, released, built, _sessions, reader, slot=_CheckingSlot(order, lose_at)
        )


@pytest.mark.parametrize("carried", [False, True], ids=["full-reconcile", "carried-delta"])
async def test_the_pass_checks_its_lock_before_each_layer_and_right_before_its_stamp(carried):
    if carried:
        async with TestSessionLocal() as s:
            s.add(
                ReservationWiringState(
                    reservation_id=uuid.UUID(CANONICAL), last_applied_fork_version=1
                )
            )
            await s.commit()
    order: list = []
    assert await _run_pass(order, None, carried=carried) == WIRING_PASS_APPLIED
    assert _flat(order) == [*FULL, "stamp"]


@pytest.mark.parametrize("carried", [False, True], ids=["full-reconcile", "carried-delta"])
@pytest.mark.parametrize("lose_at", ["l1", "l2", "l3", "stamp"])
async def test_a_pass_that_lost_its_lock_drives_and_stamps_nothing_after_the_check(
    lose_at, carried
):
    if carried:
        async with TestSessionLocal() as s:
            s.add(
                ReservationWiringState(
                    reservation_id=uuid.UUID(CANONICAL), last_applied_fork_version=1
                )
            )
            await s.commit()
    order: list = []
    with pytest.raises(WiringPassLockLost):
        await _run_pass(order, lose_at, carried=carried)
    stop = FULL.index(f"check {lose_at}")
    assert _flat(order) == FULL[: stop + 1], "nothing after the check that found the loss"
    assert "stamp" not in order
    async with TestSessionLocal() as s:
        state = await s.get(ReservationWiringState, uuid.UUID(CANONICAL))
    assert (state.last_applied_fork_version if state else None) == (1 if carried else None)


# --- what a loss does upstream -----------------------------------------------------------


def _msg(event, delivered):
    msg = MagicMock()
    msg.data = json.dumps(event).encode()
    msg.metadata.num_delivered = delivered
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


async def test_the_consumer_naks_an_event_whose_pass_lost_its_lock():
    event = {
        "event": "reservation.wiring_changed",
        "reservation_id": CANONICAL,
        "fork_version": 2,
        "released": [],
        "built": [],
    }
    msg = _msg(event, 1)
    lost = AsyncMock(side_effect=WiringPassLockLost("l2"))
    with patch.object(nats_consumer, "_verify_reservation_event", new=AsyncMock(return_value=None)):
        outcome = await process_reservation_message(msg, MagicMock(), lost, _sessions)
    assert outcome == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
