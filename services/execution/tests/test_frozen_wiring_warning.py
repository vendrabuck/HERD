"""The retry tick's frozen-wiring warning (issue #1501, the owner's piece 4).

The invariant (WIRE-RETRY-25): for every reservation whose wiring was frozen at or
before `now - FROZEN_UNSETTLED_AFTER` (or frozen with no recorded time), every row of
the four wiring ledgers (L1 cross-connects, L2 memberships, VLAN allocations, L3 pins)
whose status is not RELEASED is counted in the tick's ONE warning line under its layer,
and no other row is. The tick reads; it drives and writes nothing for the warning.

What this file pins, on in-memory SQLite:

  - the row-state table: every status the ledgers hold (and one they never write) in
    both directions, against the one settled status;
  - the freeze-age table: no state row, not frozen, frozen with no time, frozen exactly
    at the threshold, one second short of it, and long past it;
  - every table holding reservation wiring is a layer of the warning or is named, with
    its reason, as not wiring (a new ledger cannot fall outside silently);
  - `freeze_reservation_wiring` stamps `frozen_at` on the transition to frozen only;
  - the tick's line: at most one per tick, whatever the number of rows or reservations,
    at most ten ids newest freeze first (no time last, ties by id) with the total, ids
    and counts only (no reason text, no route or port content), the rows unchanged and
    no driver call; no line when nothing qualifies; a failed read reports None and does
    not fail the tick;
  - the line's repeats (FrozenUnsettledReporter, each test with its own instance and
    its own monotonic clock, never a sleep): logged when the count, a layer's rows, or
    the listed ids change, again once FROZEN_UNSETTLED_REPEAT has passed, again after a
    tick that found nothing, and not after a failed read; the tick stat carries the
    count on every tick; the tick uses the module's default instance when given none;
  - end to end through `handle_reservation_event`: a reservation whose held build is
    left FAILED intended ACTIVE by the teardown is reported once the threshold passes,
    and one whose teardown settles every row is not.

The Postgres side (the predicate on the real database, the statement running there, and
the partial indexes serving it) is in test_wiring_retry_due_predicate_live_pg.py.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services import frozen_wiring, wiring_retry_service
from app.services.frozen_wiring import (
    FROZEN_UNSETTLED_ACTION,
    FROZEN_UNSETTLED_AFTER,
    FROZEN_UNSETTLED_LIST_LIMIT,
    FROZEN_UNSETTLED_REPEAT,
    LAYERS,
    FrozenUnsettled,
    FrozenUnsettledReporter,
    find_frozen_unsettled,
)
from app.services.l1_assignment_service import freeze_reservation_wiring, stamp_last_applied
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON, handle_reservation_event
from app.services.wiring_retry_service import run_wiring_retry_tick
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._frozen_wiring_cases import (
    FREEZE_AGE_CASES,
    L2_PORT,
    MODEL,
    PORT_A,
    REASON_TEXT,
    ROUTE,
    ROW_STATE_CASES,
    SWITCH,
    make_row,
)
from tests._upstream_stub import StubUpstreamReader, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


CONNECTION_TYPE = {"l1": "Layer 1 Switch", "l2": "Layer 2 Switch", "l3": "Layer 3 Switch"}
LAYER_NAMES = [layer for layer, _ in LAYERS]
SUCCESS = {"success": True, "output": {}, "error": None, "duration_ms": 1}
TEMPLATE = {"id": "t", "name": "t", "sections": []}
DRIVER_ID = str(uuid.uuid4())
WIRING_ACTIONS = (
    "connect_ports",
    "disconnect_ports",
    "add_to_vlan",
    "remove_from_vlan",
    "create_vlan",
    "delete_vlan",
    "configure_route",
    "remove_route",
)

# Tables that hold per-reservation state with a status column but are not wiring, each
# with the reason it is outside the warning.
NOT_WIRING = {
    "execution_runs": "the per-action audit log of driver runs; a run is history, not "
    "state left on a device",
    "dynamic_instances": "dynamic resources (VMs), torn down from their own ledger with "
    "their own log lines (dynamic-resources.md)",
}


def _clock() -> datetime:
    return datetime.now(timezone.utc)


async def _state(reservation, *, frozen=True, frozen_at=None) -> None:
    async with TestSessionLocal() as s:
        s.add(
            ReservationWiringState(reservation_id=reservation, frozen=frozen, frozen_at=frozen_at)
        )
        await s.commit()


async def _seed(layer, reservation, status, intended="ACTIVE", *, n=0, **cols):
    """One committed row of `layer` (tests/_frozen_wiring_cases.make_row)."""
    row = make_row(layer, reservation, status, intended, n=n, **cols)
    async with TestSessionLocal() as s:
        s.add(row)
        await s.commit()
        return row.id


async def _find(now: datetime):
    async with TestSessionLocal() as s:
        return await find_frozen_unsettled(s, now)


async def _snapshot() -> dict:
    out = {}
    async with TestSessionLocal() as s:
        for layer, model in MODEL.items():
            for row in (await s.execute(select(model))).scalars():
                cols = (row.status,)
                if layer != "l2_allocation":
                    cols += (row.intended, row.attempts, row.last_error, row.claimed_until)
                out[(layer, row.id)] = cols
        for state in (await s.execute(select(ReservationWiringState))).scalars():
            out[("state", state.reservation_id)] = (state.frozen, state.frozen_at)
    return out


async def _device(device_id, client=None):
    for layer, switch in SWITCH.items():
        if str(device_id) == str(switch):
            return {
                "id": str(switch),
                "name": layer,
                "template_id": "t",
                "driver_id": DRIVER_ID,
                "driver_sha256": "sha",
                "driver_filename": "d.zip",
                "connection_type": CONNECTION_TYPE[layer],
                "field_data": {},
            }
    return None


def _recorder():
    calls: list[str] = []

    def execute_fn(driver_path, action, context, **kwargs):
        calls.append(action)
        return SUCCESS

    return execute_fn, calls


def _patches(execute_fn, stack: ExitStack) -> StubUpstreamReader:
    """Enter the driver and handler patches on `stack`; return the stub reader for the
    switch and template reads."""
    for p in (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        patch("app.services.nats_consumer._execute_dynamic_teardown", new=AsyncMock()),
    ):
        stack.enter_context(p)
    return StubUpstreamReader(devices=_device, templates=always(TEMPLATE))


class _MonotonicClock:
    """A monotonic clock the test moves by hand; it starts at an arbitrary point."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, by: timedelta) -> None:
        self.now += by.total_seconds()


def _reporter() -> FrozenUnsettledReporter:
    return FrozenUnsettledReporter(clock=_MonotonicClock())


async def _tick(execute_fn, reporter: FrozenUnsettledReporter | None = None) -> dict:
    """One tick; with no reporter given, a fresh one of its own, so no test reads or
    leaves state in the module's default instance unless it means to. The tick's settling
    of what an ended reservation owes nothing for (WIRE-RETRY-33) is left out: rows it takes
    stand here for rows that stay."""
    settle = {"settle_ended_reservations": AsyncMock(return_value={})}
    with ExitStack() as stack:
        stack.enter_context(patch.multiple(wiring_retry_service, **settle))
        reader = _patches(execute_fn, stack)
        return await run_wiring_retry_tick(
            _db_session_factory(),
            reporter=reporter if reporter is not None else _reporter(),
            reader=reader,
        )


# The attributes every LogRecord has, plus the two the formatter and caplog add.
_PLAIN_RECORD_ATTRIBUTES = frozenset(
    vars(logging.LogRecord("n", logging.WARNING, "p", 1, "m", (), None))
) | {"message", "asctime"}


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == FROZEN_UNSETTLED_ACTION]


# --- The row-state table --------------------------------------------------------------


@pytest.mark.parametrize("layer, status, intended, reported", ROW_STATE_CASES)
async def test_every_row_state_is_reported_unless_released(layer, status, intended, reported):
    """One row in each state on a reservation frozen two hours ago, with a live
    reservation and a recently frozen one holding the same kind of row: only the old
    frozen one's row counts, and only when it is not RELEASED. The direction, the reason,
    and the attempts do not matter."""
    now = _clock()
    old, live, recent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _state(old, frozen_at=now - 2 * FROZEN_UNSETTLED_AFTER)
    await _state(live, frozen=False)
    await _state(recent, frozen_at=now - timedelta(minutes=5))
    for n, reservation in enumerate((old, live, recent)):
        await _seed(layer, reservation, status, intended, n=n)

    found = await _find(now)

    expected_rows = {name: 0 for name in LAYER_NAMES}
    if reported:
        expected_rows[layer] = 1
    assert found.rows == expected_rows
    assert found.reservations == (1 if reported else 0)
    assert found.reservation_ids == ([str(old)] if reported else [])


def test_the_table_covers_every_layer_and_every_status_the_ledgers_write():
    """The table's layers are exactly the warning's, and for each ledger the table
    holds the statuses ACTIVE, FAILED, RELEASED (ACTIVE, RELEASED for an allocation).
    The statuses are a written list, not read from the writers, so a status a new
    writer stores is not checked to be in the table; the table's unwritten status
    (UNWRITTEN_STATUS) pins that any status but RELEASED is reported."""
    assert {layer for layer, *_ in ROW_STATE_CASES} == set(LAYER_NAMES)
    assert {(layer, model) for layer, model in LAYERS} == set(MODEL.items())
    for layer in ("l1", "l2", "l3"):
        assert {s for lay, s, *_ in ROW_STATE_CASES if lay == layer} >= {
            "ACTIVE",
            "FAILED",
            "RELEASED",
        }
    assert {s for lay, s, *_ in ROW_STATE_CASES if lay == "l2_allocation"} >= {
        "ACTIVE",
        "RELEASED",
    }


def test_every_table_of_reservation_state_is_a_layer_or_named_not_wiring():
    """A table on the service's metadata with both `reservation_id` and `status` is
    either a layer of the warning or listed in NOT_WIRING with its reason, so a new
    wiring ledger with those two columns cannot be left outside the warning by
    accident.

    Its limits: it matches the two column names only, so a ledger whose status column
    has another name, and a child ledger keyed only by a parent's id (no
    `reservation_id` of its own), are not seen."""
    tables = {
        t.name
        for t in Base.metadata.tables.values()
        if {"reservation_id", "status"} <= set(t.c.keys())
    }
    layered = {model.__tablename__ for _, model in LAYERS}
    assert layered & set(NOT_WIRING) == set()
    assert tables == layered | set(NOT_WIRING)


# --- The freeze-age table -------------------------------------------------------------


@pytest.mark.parametrize(
    "state, reported",
    [(state, reported) for _, state, reported in FREEZE_AGE_CASES],
    ids=[case for case, *_ in FREEZE_AGE_CASES],
)
async def test_the_threshold_is_measured_from_the_freeze(state, reported):
    """The age is the time since `frozen_at`, never the row's: every row here was
    created a year before `now`. A frozen row with no time counts as past any
    threshold; at exactly the threshold it is reported, one second short it is not."""
    now = _clock()
    cutoff = now - FROZEN_UNSETTLED_AFTER
    reservation = uuid.uuid4()
    if state is not None:
        frozen, offset = state
        await _state(
            reservation, frozen=frozen, frozen_at=None if offset is None else cutoff + offset
        )
    for layer in LAYER_NAMES:
        await _seed(layer, reservation, "ACTIVE", created_at=now - timedelta(days=365))

    found = await _find(now)

    assert found.reservations == (1 if reported else 0)
    assert found.rows == {layer: (1 if reported else 0) for layer in LAYER_NAMES}


def test_the_threshold_is_one_hour_and_the_list_ten():
    """Fixed in code (provisioning-and-wiring.md section 11), not settings."""
    assert FROZEN_UNSETTLED_AFTER == timedelta(hours=1)
    assert FROZEN_UNSETTLED_LIST_LIMIT == 10


def test_the_repeat_interval_is_one_hour():
    """Fixed in code (provisioning-and-wiring.md section 11), not a setting."""
    assert FROZEN_UNSETTLED_REPEAT == timedelta(hours=1)


# --- The freeze stamp -----------------------------------------------------------------


async def test_the_first_freeze_stamps_frozen_at_and_a_redelivery_keeps_it():
    reservation = uuid.uuid4()
    before = _clock()
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, reservation)
    after = _clock()
    async with TestSessionLocal() as s:
        stamped = (await s.get(ReservationWiringState, reservation)).frozen_at
    assert stamped is not None
    assert before.replace(tzinfo=None) <= stamped.replace(tzinfo=None) <= after.replace(tzinfo=None)

    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, reservation)
    async with TestSessionLocal() as s:
        row = await s.get(ReservationWiringState, reservation)
    assert (row.frozen, row.frozen_at) == (True, stamped)


async def test_freezing_a_row_that_was_not_frozen_stamps_it():
    """A reservation whose wiring was applied has a state row (stamp_last_applied) that
    is not frozen; its freeze is the transition and stamps the time."""
    reservation = uuid.uuid4()
    async with TestSessionLocal() as s:
        await stamp_last_applied(s, reservation, 3)
    async with TestSessionLocal() as s:
        assert (await s.get(ReservationWiringState, reservation)).frozen_at is None
        await freeze_reservation_wiring(s, reservation)
    async with TestSessionLocal() as s:
        row = await s.get(ReservationWiringState, reservation)
    assert row.frozen is True
    assert row.frozen_at is not None
    assert row.last_applied_fork_version == 3


async def test_a_row_frozen_before_the_column_existed_keeps_no_time():
    """A redelivered terminal event on a row frozen with no `frozen_at` leaves it NULL,
    so it stays reported as frozen long ago instead of restarting the clock."""
    reservation = uuid.uuid4()
    await _state(reservation, frozen_at=None)
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, reservation)
    async with TestSessionLocal() as s:
        row = await s.get(ReservationWiringState, reservation)
    assert (row.frozen, row.frozen_at) == (True, None)


@pytest.mark.parametrize("competitor_frozen", [False, True])
async def test_a_freeze_that_loses_its_insert_race_stamps_only_an_unfrozen_winner(
    competitor_frozen,
):
    """The insert race: another writer's row lands first. Our freeze re-reads it and
    stamps the time only when that row was not frozen yet; a frozen winner keeps its
    own stamp."""
    reservation = uuid.uuid4()
    theirs = _clock() - timedelta(minutes=7)
    async with TestSessionLocal() as s:
        real_execute = s.execute
        calls = {"n": 0}

        async def execute_miss_once(*args, **kwargs):
            if calls["n"] == 0:
                calls["n"] += 1
                async with TestSessionLocal() as competitor:
                    competitor.add(
                        ReservationWiringState(
                            reservation_id=reservation,
                            frozen=competitor_frozen,
                            frozen_at=theirs if competitor_frozen else None,
                        )
                    )
                    await competitor.commit()
                return await real_execute(
                    select(ReservationWiringState).where(
                        ReservationWiringState.reservation_id == uuid.UUID(int=0)
                    )
                )
            return await real_execute(*args, **kwargs)

        s.execute = execute_miss_once
        await freeze_reservation_wiring(s, reservation)
    async with TestSessionLocal() as s:
        row = await s.get(ReservationWiringState, reservation)
    assert row.frozen is True
    if competitor_frozen:
        assert row.frozen_at.replace(tzinfo=None) == theirs.replace(tzinfo=None)
    else:
        assert row.frozen_at is not None
        assert row.frozen_at.replace(tzinfo=None) > theirs.replace(tzinfo=None)


# --- The tick's line ------------------------------------------------------------------


async def _seed_twelve_stuck(now: datetime) -> list[uuid.UUID]:
    """Twelve old frozen reservations holding rows no tick drives (ACTIVE rows, frozen
    builds, a pinned release, ACTIVE allocations), in a known freeze order: ten timed,
    newest first, then two with no time. Returns them in the order the line must list
    them, so the ten listed are the timed ones."""
    no_time = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    timed = [uuid.uuid4() for _ in range(10)]
    for reservation in no_time:
        await _state(reservation, frozen_at=None)
    for i, reservation in enumerate(timed):
        await _state(reservation, frozen_at=now - timedelta(days=10) + timedelta(hours=i))
    ordered = list(reversed(timed)) + no_time
    for i, reservation in enumerate(ordered):
        await _seed("l1", reservation, "ACTIVE", n=i)
        await _seed("l1", reservation, "FAILED", "ACTIVE", n=100 + i)
        if i % 2:
            await _seed("l2", reservation, "FAILED", "ACTIVE", n=i)
            await _seed("l2_allocation", reservation, "ACTIVE", n=i)
        if i % 3 == 0:
            await _seed(
                "l3",
                reservation,
                "FAILED",
                "RELEASED",
                last_error=f"{WIRING_UNRESOLVABLE_REASON}: switch {SWITCH['l3']} not found",
            )
    return ordered


async def _seed_not_reported(now: datetime) -> None:
    """Rows that must not count: a live reservation's, a recently frozen one's, and an
    old frozen one's RELEASED rows."""
    live, recent, settled = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _state(live, frozen=False)
    await _state(recent, frozen_at=now - timedelta(minutes=10))
    await _state(settled, frozen_at=now - timedelta(days=2))
    for layer in LAYER_NAMES:
        await _seed(layer, live, "ACTIVE", n=500)
        await _seed(layer, recent, "ACTIVE", n=600)
        await _seed(layer, settled, "RELEASED", "RELEASED", n=700)


async def test_one_bounded_line_per_tick_with_ids_and_counts_only(caplog):
    """Twelve stuck reservations, about forty rows: the first tick logs exactly one
    warning, naming the total, the per-layer row counts, the threshold, and the ten
    newest freezes (newest first; the two with no time are past the ten). Nothing else
    is in it: no reason text, no port, no route. The second tick, nothing changed,
    logs no line and still reports the count. The tick drives nothing and changes no
    row."""
    now = _clock()
    ordered = await _seed_twelve_stuck(now)
    await _seed_not_reported(now)
    before = await _snapshot()

    execute_fn, calls = _recorder()
    reporter = _reporter()
    with caplog.at_level(logging.DEBUG, logger="app.services.wiring_retry_service"):
        first = await _tick(execute_fn, reporter)
        second = await _tick(execute_fn, reporter)

    records = _warnings(caplog)
    assert len(records) == 1, "one line, and no repeat of an unchanged report"
    expected_rows = {"l1": 24, "l2": 6, "l2_allocation": 6, "l3": 4}
    listed = [str(r) for r in ordered[:FROZEN_UNSETTLED_LIST_LIMIT]]
    for record in records:
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            "wiring retry tick: 12 ended reservation(s) hold wiring rows that are not "
            "RELEASED 3600 seconds or more after their wiring was frozen (rows: l1 24, "
            "l2 6, l2_allocation 6, l3 4); newest freeze first, at most 10 listed: "
            + ", ".join(listed)
        )
        # Every attribute the call added to the record (its `extra`), so a field added
        # later is seen here, not only the fields this test knows.
        fields = {k: v for k, v in vars(record).items() if k not in _PLAIN_RECORD_ATTRIBUTES}
        assert fields == {
            "action": FROZEN_UNSETTLED_ACTION,
            "reservations": 12,
            "reservation_ids": listed,
            "threshold_seconds": 3600,
            **{f"{layer}_rows": n for layer, n in expected_rows.items()},
        }
        text = record.getMessage() + repr(fields)
        for leaked in (
            REASON_TEXT,
            "198.51.100",
            PORT_A,
            L2_PORT,
            ROUTE["destination"],
            "not found",
        ):
            assert leaked not in text
    assert first["frozen_unsettled_reservations"] == 12
    assert second["frozen_unsettled_reservations"] == 12
    assert [c for c in calls if c in WIRING_ACTIONS] == []
    assert await _snapshot() == before


async def test_no_line_when_no_reservation_qualifies(caplog):
    now = _clock()
    await _seed_not_reported(now)

    execute_fn, _calls = _recorder()
    with caplog.at_level(logging.DEBUG, logger="app.services.wiring_retry_service"):
        stats = await _tick(execute_fn)

    assert _warnings(caplog) == []
    assert stats["frozen_unsettled_reservations"] == 0


async def test_a_failed_read_reports_none_and_the_tick_still_drives(caplog):
    """Best-effort, like the excluded counts: the read raising logs one warning with no
    action of its own, reports None, and the tick still drives what it selected."""
    reservation = uuid.uuid4()
    await _state(reservation, frozen_at=None)
    row_id = await _seed("l1", reservation, "FAILED", "RELEASED", last_error="driver timeout")

    execute_fn, calls = _recorder()
    with (
        patch(
            "app.services.wiring_retry_service.find_frozen_unsettled",
            new=AsyncMock(side_effect=RuntimeError("read failed")),
        ),
        caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"),
    ):
        stats = await _tick(execute_fn)

    assert stats["frozen_unsettled_reservations"] is None
    assert stats["released"] == 1
    assert "disconnect_ports" in calls
    assert _warnings(caplog) == []
    assert any(
        r.getMessage().startswith(
            "wiring retry tick: could not read the unsettled wiring of frozen reservations"
        )
        for r in caplog.records
    )
    async with TestSessionLocal() as s:
        assert (await s.get(L1ConnectionAssignment, row_id)).status == "RELEASED"


async def test_the_read_happens_before_the_tick_drives():
    """A release row the tick settles in this very tick is still counted on this
    tick's line (the read comes first) and is gone from the next one."""
    reservation = uuid.uuid4()
    await _state(reservation, frozen_at=None)
    await _seed("l1", reservation, "FAILED", "RELEASED", last_error="driver timeout")

    execute_fn, _calls = _recorder()
    first = await _tick(execute_fn)
    second = await _tick(execute_fn)

    assert first["released"] == 1
    assert (first["frozen_unsettled_reservations"], second["frozen_unsettled_reservations"]) == (
        1,
        0,
    )


async def test_the_ids_are_newest_freeze_first_with_no_time_last_and_ties_by_id():
    """The listed ids: the newest freeze first, two freezes at the same time by id, and
    the frozen rows with no time (frozen before the column existed) after every timed
    one, also by id."""
    now = _clock()
    newest = uuid.uuid4()
    tied = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    older = uuid.uuid4()
    no_time = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    await _state(newest, frozen_at=now - timedelta(hours=2))
    for reservation in tied:
        await _state(reservation, frozen_at=now - timedelta(hours=3))
    await _state(older, frozen_at=now - timedelta(days=5))
    for reservation in no_time:
        await _state(reservation, frozen_at=None)
    for n, reservation in enumerate([*no_time, older, *reversed(tied), newest]):
        await _seed("l1", reservation, "ACTIVE", n=n)

    found = await _find(now)

    assert found.reservation_ids == [str(r) for r in [newest, *tied, older, *no_time]]


# --- The line's repeats ---------------------------------------------------------------


async def _stuck(reservation, frozen_at, n: int) -> None:
    """A frozen reservation holding one ACTIVE cross-connect, which no tick drives."""
    await _state(reservation, frozen_at=frozen_at)
    await _seed("l1", reservation, "ACTIVE", n=n)


async def _set_freeze(reservation, frozen_at) -> None:
    async with TestSessionLocal() as s:
        await s.execute(
            update(ReservationWiringState)
            .where(ReservationWiringState.reservation_id == reservation)
            .values(frozen_at=frozen_at)
        )
        await s.commit()


async def _lines(caplog, execute_fn, reporter, ticks: int = 1) -> list[logging.LogRecord]:
    """The warning lines `ticks` ticks log, with every tick's stat checked present."""
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        for _ in range(ticks):
            stats = await _tick(execute_fn, reporter)
            assert stats["frozen_unsettled_reservations"] is not None
    return _warnings(caplog)


async def test_the_same_report_on_three_ticks_is_logged_once(caplog):
    now = _clock()
    for n in range(3):
        await _stuck(uuid.uuid4(), now - timedelta(days=n + 1), n)
    execute_fn, _calls = _recorder()
    reporter = _reporter()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        stats = [await _tick(execute_fn, reporter) for _ in range(3)]

    assert len(_warnings(caplog)) == 1
    assert [s["frozen_unsettled_reservations"] for s in stats] == [3, 3, 3]


async def test_a_reservation_that_crosses_the_threshold_is_logged_at_once_and_named_first(
    caplog,
):
    """Ten old stuck reservations fill the list; an eleventh, frozen just over the
    threshold ago, is logged on the very next tick, first, and the oldest drops off."""
    now = _clock()
    old = [uuid.uuid4() for _ in range(FROZEN_UNSETTLED_LIST_LIMIT)]
    for n, reservation in enumerate(old):
        await _stuck(reservation, now - timedelta(days=30 - n), n)
    execute_fn, _calls = _recorder()
    reporter = _reporter()
    (first,) = await _lines(caplog, execute_fn, reporter, ticks=2)
    assert first.reservation_ids == [str(r) for r in reversed(old)]

    new = uuid.uuid4()
    await _stuck(new, now - FROZEN_UNSETTLED_AFTER - timedelta(minutes=1), 99)

    (line,) = await _lines(caplog, execute_fn, reporter)
    assert line.reservations == FROZEN_UNSETTLED_LIST_LIMIT + 1
    assert line.reservation_ids[0] == str(new)
    assert line.reservation_ids == [str(new)] + [str(r) for r in reversed(old)][:-1]


async def test_a_changed_row_count_is_logged_at_once(caplog):
    """The same reservations, one more row on one of them: a new line."""
    now = _clock()
    reservation = uuid.uuid4()
    await _stuck(reservation, now - timedelta(days=1), 0)
    execute_fn, _calls = _recorder()
    reporter = _reporter()
    assert len(await _lines(caplog, execute_fn, reporter, ticks=2)) == 1

    await _seed("l2_allocation", reservation, "ACTIVE", n=1)

    (line,) = await _lines(caplog, execute_fn, reporter)
    assert (line.reservations, line.l1_rows, line.l2_allocation_rows) == (1, 1, 1)


async def test_an_unchanged_report_is_logged_again_once_the_repeat_interval_has_passed(caplog):
    """No line one second short of FROZEN_UNSETTLED_REPEAT after the last one; a line
    at exactly the interval; then quiet again, counted from that line."""
    now = _clock()
    await _stuck(uuid.uuid4(), now - timedelta(days=1), 0)
    execute_fn, _calls = _recorder()
    clock = _MonotonicClock()
    reporter = FrozenUnsettledReporter(clock=clock)
    assert len(await _lines(caplog, execute_fn, reporter)) == 1

    clock.advance(FROZEN_UNSETTLED_REPEAT - timedelta(seconds=1))
    assert await _lines(caplog, execute_fn, reporter) == []
    clock.advance(timedelta(seconds=1))
    assert len(await _lines(caplog, execute_fn, reporter)) == 1
    clock.advance(FROZEN_UNSETTLED_REPEAT - timedelta(seconds=1))
    assert await _lines(caplog, execute_fn, reporter) == []


async def test_a_tick_that_finds_nothing_resets_the_report(caplog):
    """The set, then a tick on which nothing qualifies, then the same set again (no
    time has passed on the reporter's clock): the set is logged again."""
    now = _clock()
    reservation = uuid.uuid4()
    frozen_at = now - timedelta(days=1)
    await _stuck(reservation, frozen_at, 0)
    execute_fn, _calls = _recorder()
    reporter = _reporter()
    (first,) = await _lines(caplog, execute_fn, reporter)

    await _set_freeze(reservation, _clock())
    assert await _lines(caplog, execute_fn, reporter) == []
    assert (reporter.last_signature, reporter.last_logged) == (None, None)
    await _set_freeze(reservation, frozen_at)

    (again,) = await _lines(caplog, execute_fn, reporter)
    assert again.getMessage() == first.getMessage()


async def test_a_failed_read_between_two_identical_reports_neither_logs_nor_resets(caplog):
    now = _clock()
    await _stuck(uuid.uuid4(), now - timedelta(days=1), 0)
    execute_fn, _calls = _recorder()
    reporter = _reporter()
    assert len(await _lines(caplog, execute_fn, reporter)) == 1
    remembered = (reporter.last_signature, reporter.last_logged)

    caplog.clear()
    with (
        patch(
            "app.services.wiring_retry_service.find_frozen_unsettled",
            new=AsyncMock(side_effect=RuntimeError("read failed")),
        ),
        caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"),
    ):
        failed = await _tick(execute_fn, reporter)
    assert failed["frozen_unsettled_reservations"] is None
    assert _warnings(caplog) == []
    assert (reporter.last_signature, reporter.last_logged) == remembered

    assert await _lines(caplog, execute_fn, reporter) == []


async def test_the_tick_uses_the_module_reporter_when_given_none(caplog, monkeypatch):
    """Without a reporter argument the tick reports through
    `frozen_wiring.DEFAULT_REPORTER`, the same instance on every tick, so the bound
    holds across the loop's ticks."""
    now = _clock()
    await _stuck(uuid.uuid4(), now - timedelta(days=1), 0)
    default = _reporter()
    monkeypatch.setattr(frozen_wiring, "DEFAULT_REPORTER", default)
    execute_fn, _calls = _recorder()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        for _ in range(2):
            with ExitStack() as stack:
                reader = _patches(execute_fn, stack)
                await run_wiring_retry_tick(_db_session_factory(), reader=reader)

    assert len(_warnings(caplog)) == 1
    assert default.last_signature is not None


def _found(reservations=2, rows=None, ids=("a", "b")) -> FrozenUnsettled:
    rows = rows or {"l1": 1, "l2": 0, "l2_allocation": 0, "l3": 1}
    return FrozenUnsettled(reservations, dict(rows), list(ids))


@pytest.mark.parametrize(
    "changed",
    [
        _found(reservations=3),
        *[
            _found(rows={**{"l1": 1, "l2": 0, "l2_allocation": 0, "l3": 1}, layer: 7})
            for layer in ("l1", "l2", "l2_allocation", "l3")
        ],
        _found(ids=("a", "c")),
        _found(ids=("b", "a")),
    ],
    ids=["count", "l1_rows", "l2_rows", "l2_allocation_rows", "l3_rows", "an_id", "id_order"],
)
def test_every_part_of_the_line_is_in_the_signature(changed):
    """A report that differs from the last line in any one part (the count, one layer's
    rows, an id, the order of the ids) is logged with no time passed; the same report
    is not."""
    log = logging.getLogger("test_frozen_wiring_signature")
    reporter = _reporter()
    assert reporter.report(log, _found()) is True
    assert reporter.report(log, _found()) is False
    assert reporter.report(log, changed) is True


# --- The statement's shape ------------------------------------------------------------


def test_each_layer_has_the_partial_index_the_read_goes_through():
    """Each layer's table carries `ix_<table>_unreleased_reservation` on
    `reservation_id` with exactly the read's status test, on both dialects, so the
    per-tick read never scans the RELEASED history."""
    for _, model in LAYERS:
        table = model.__table__
        (index,) = [i for i in table.indexes if i.name == f"ix_{table.name}_unreleased_reservation"]
        assert [c.name for c in index.columns] == ["reservation_id"]
        assert str(index.dialect_options["postgresql"]["where"]) == "status <> 'RELEASED'"
        assert str(index.dialect_options["sqlite"]["where"]) == "status <> 'RELEASED'"


def test_the_read_tests_the_settled_status_and_the_freeze_only():
    """The rendered statement selects each ledger's rows by `status != 'RELEASED'`
    alone (the partial index's predicate), reads no other column of a row, and tests
    the freeze once per distinct reservation in a correlated EXISTS, with no JOIN."""
    sql = str(
        frozen_wiring.counted_rows(datetime(2026, 1, 1, tzinfo=timezone.utc)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    for _, model in LAYERS:
        table = model.__tablename__
        assert f"FROM {table} \nWHERE {table}.status != 'RELEASED'" in sql, sql
        for column in ("intended", "attempts", "last_error", "claimed_until", "created_at"):
            assert f"{table}.{column}" not in sql
    assert sql.count("reservation_wiring_state.frozen IS true") == 1
    assert "SELECT DISTINCT unsettled_rows.reservation_id" in sql
    assert (
        "WHERE EXISTS (SELECT 1 AS anon_1 \nFROM reservation_wiring_state \n"
        "WHERE reservation_wiring_state.reservation_id = "
        "unsettled_reservations.reservation_id AND"
    ) in sql
    assert " JOIN " not in sql


# --- End to end through the terminal event ---------------------------------------------


async def _age_the_freeze(reservation, by: timedelta) -> None:
    async with TestSessionLocal() as s:
        await s.execute(
            update(ReservationWiringState)
            .where(ReservationWiringState.reservation_id == reservation)
            .values(frozen_at=ReservationWiringState.frozen_at - by)
        )
        await s.commit()


async def _terminal_event(reservation, execute_fn) -> None:
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        await handle_reservation_event(
            {"event": "reservation.cancelled", "reservation_id": str(reservation), "user_id": "u"},
            _db_session_factory(),
            reader=reader,
        )


async def test_a_held_build_left_failed_by_the_teardown_is_reported_once_the_threshold_passes(
    caplog,
):
    """The known limit WIRE-TEARDOWN-6 leaves behind: a retry pass holds a live claim on
    a FAILED intended-ACTIVE L1 row when the reservation ends, the teardown leaves the
    row alone, and the holder's process ends before its record, so its claim expires. No
    pass drives the row. Before the threshold the tick says nothing; once it has passed,
    the line names the reservation with one L1 row, and the row is still as it was."""
    from app.services.wiring_claim import WiringRowClaims

    reservation = uuid.uuid4()
    row_id = await _seed("l1", reservation, "FAILED", "ACTIVE", last_error="driver timeout")
    holder = WiringRowClaims()
    async with TestSessionLocal() as s:
        assert await holder.claim(s, L1ConnectionAssignment, row_id, intended="ACTIVE") is True

    execute_fn, calls = _recorder()
    await _terminal_event(reservation, execute_fn)
    assert calls == []
    async with TestSessionLocal() as s:
        row = await s.get(L1ConnectionAssignment, row_id)
        row.claimed_until = row.claimed_until - timedelta(days=1)
        await s.commit()

    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        early = await _tick(execute_fn)
    assert early["frozen_unsettled_reservations"] == 0
    assert _warnings(caplog) == []

    await _age_the_freeze(reservation, FROZEN_UNSETTLED_AFTER)
    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        late = await _tick(execute_fn)
    assert late["frozen_unsettled_reservations"] == 1
    (record,) = _warnings(caplog)
    assert (record.reservation_ids, record.l1_rows, record.l2_rows, record.l3_rows) == (
        [str(reservation)],
        1,
        0,
        0,
    )
    async with TestSessionLocal() as s:
        row = await s.get(L1ConnectionAssignment, row_id)
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "driver timeout")
    assert [c for c in calls if c in WIRING_ACTIONS] == []


async def test_a_reservation_whose_teardown_settles_every_row_is_never_reported(caplog):
    """The ordinary end: ACTIVE wiring on L1, L2 (with its allocation), and L3 is
    removed by the teardown; a day after the freeze the tick reports nothing."""
    reservation = uuid.uuid4()
    await _seed("l1", reservation, "ACTIVE", last_error=None)
    allocation = await _seed("l2_allocation", reservation, "ACTIVE")
    await _seed("l2", reservation, "ACTIVE", vlan_assignment_id=allocation, last_error=None)
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=reservation, device_id=SWITCH["l3"], routes=[ROUTE], status="ACTIVE"
            )
        )
        await s.commit()

    execute_fn, calls = _recorder()
    await _terminal_event(reservation, execute_fn)
    assert {"disconnect_ports", "remove_from_vlan", "delete_vlan", "remove_route"} <= set(calls)

    await _age_the_freeze(reservation, timedelta(days=1))
    with caplog.at_level(logging.WARNING, logger="app.services.wiring_retry_service"):
        stats = await _tick(execute_fn)
    assert stats["frozen_unsettled_reservations"] == 0
    assert _warnings(caplog) == []
