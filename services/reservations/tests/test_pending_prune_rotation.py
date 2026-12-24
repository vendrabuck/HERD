"""The pending fork-prune reconciler rotates by attempt time (issue #1528).

Before #1528 the reconciler took the 20 marked rows with the oldest `updated_at` each
tick. A prune that keeps failing writes nothing, so that row's `updated_at` never moved
and twenty such rows held every batch: a newer marker whose prune would succeed was
never reached. The reconciler now stamps `pending_fork_prune_attempted_at` with the
tick's time on every row it takes, before it handles the row, and orders by that
column (never-stamped rows first), then `updated_at`, then `id`.

The invariant pinned here, as a space and not one instance (RES-FORK-17): the batch is a
rotation, so with M marked rows every one of them is taken at least once in every
ceil(M / 20) consecutive ticks, and S rows that keep failing delay any other marked row
by at most ceil(S / 20) ticks. A row is taken on tick ceil(p / 20), where p is its place
in the order; the tests compute p from the seeded state and check both the exact tick
and the stated bound.

Also pinned: the stamp is written on every branch (an attempt that fails, raises out
of the tick, or converges; the heal, the terminal clear, the bad-entry clear) and only
on the rows the tick takes; it never moves `updated_at`, the status, or the marker; it
is one UPDATE of the stamp column keyed by id; a status compare-and-swap committed
between the reconciler's SELECT and the stamp survives it; the order is total, with
NULLS FIRST spelled out for Postgres (SQLite already sorts NULLs first on ASC, so the
compiled-SQL test is what catches its removal in this suite; the live proof is in
test_pending_fork_prune_live_pg.py).

The sweep and the helpers open their own AsyncSessionLocal against the app engine, so
this suite shares that engine (as test_pending_fork_prune.py does).
"""

import math
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.config import settings
from app.database import Base, engine
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.reservation_service import (
    _claim_status_transition,
    _stamp_pending_prune_attempt,
)
from app.tasks.expiration import (
    _PENDING_PRUNE_BATCH,
    _pending_prune_stmt,
    _run_pending_prune_reconcile,
)
from sqlalchemy import Text, event, literal, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._fork_prune_permits import GivingPermits

TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.uuid4()
INTERNAL_TOKEN = "test-internal-token"
BATCH = _PENDING_PRUNE_BATCH


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)


def _naive(value: datetime | None) -> datetime | None:
    # SQLite hands DateTime(timezone=True) back without its tzinfo.
    return None if value is None else value.replace(tzinfo=None)


async def _insert(
    status: ReservationStatus = ReservationStatus.ACTIVE,
    *,
    pending: list | None = None,
    topology_id: uuid.UUID | None = None,
    updated_at: datetime | None = None,
    attempted_at: datetime | None = None,
    rid: uuid.UUID | None = None,
) -> uuid.UUID:
    res = Reservation(
        id=rid or uuid.uuid4(),
        user_id=USER_ID,
        owner_name="owner",
        device_ids=[str(uuid.uuid4())],
        topology_id=topology_id,
        topology_type=TopologyType.PHYSICAL,
        purpose="t",
        start_time=NOW - timedelta(hours=1),
        end_time=NOW + timedelta(hours=2),
        status=status,
        pending_fork_prune_device_ids=pending,
    )
    async with TestSessionLocal() as db:
        db.add(res)
        await db.commit()
        rid = res.id
        await db.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(
                pending_fork_prune_attempted_at=attempted_at,
                updated_at=updated_at or NOW,
            )
        )
        await db.commit()
    return rid


async def _row(rid: uuid.UUID):
    async with TestSessionLocal() as db:
        return (
            await db.execute(
                select(
                    Reservation.status,
                    Reservation.updated_at,
                    Reservation.pending_fork_prune_attempted_at,
                    Reservation.pending_fork_prune_device_ids.is_(None).label("marker_is_null"),
                    Reservation.pending_fork_prune_device_ids,
                ).where(Reservation.id == rid)
            )
        ).one()


async def _selected() -> list[uuid.UUID]:
    async with TestSessionLocal() as db:
        return [row.id for row in (await db.execute(_pending_prune_stmt())).all()]


def _resp(status_code: int, body: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = ""
    resp.json.return_value = body or {}
    return resp


def _converged_body() -> dict:
    return {"fork_id": str(uuid.uuid4()), "version_number": 1, "changed": False, "released": []}


def _rid_of(path: str) -> uuid.UUID:
    # /internal/forks/{reservation_id}/prune-devices
    return uuid.UUID(path.split("/")[3])


def _cabling(ticks: list[list[uuid.UUID]], succeeds: set[uuid.UUID]):
    """Cabling's prune route: records which reservation each call is for, in the
    current tick's list; answers 200 (converged) for `succeeds`, and is unreachable
    for every other reservation (the prune fails and the marker stays)."""

    async def fork_call(method, path, json_body=None):
        rid = _rid_of(path)
        ticks[-1].append(rid)
        if rid in succeeds:
            return _resp(200, _converged_body())
        raise RuntimeError("cabling down")

    return patch(
        "app.services.reservation_service._cabling_fork_call",
        new=GivingPermits(AsyncMock(side_effect=fork_call)),
    )


async def _run_ticks(n: int, ticks: list[list[uuid.UUID]]) -> None:
    for _ in range(n):
        ticks.append([])
        await _run_pending_prune_reconcile()


def _tick_taken(ticks: list[list[uuid.UUID]], rid: uuid.UUID) -> int | None:
    for number, taken in enumerate(ticks, start=1):
        if rid in taken:
            return number
    return None


# --- The issue's own case, and the starvation as a space -------------------------------


@pytest.mark.asyncio
async def test_twenty_rows_that_keep_failing_cannot_hold_the_batch_from_a_newer_marker():
    """#1528's "Done when": 20 ACTIVE rows whose prune fails every tick, all older than
    a 21st whose prune succeeds. Under the old order (updated_at alone, which a failed
    prune never moves) the same 20 were the batch on every tick and the 21st was never
    tried. Now tick 1 takes the 20 and stamps them, so tick 2 takes the 21st first:
    within the bound 1 + ceil(20 / 20) = 2."""
    oldest = NOW - timedelta(days=1)
    stuck = [
        await _insert(pending=[str(uuid.uuid4())], updated_at=oldest + timedelta(seconds=i))
        for i in range(BATCH)
    ]
    dut = uuid.uuid4()
    newer = await _insert(pending=[str(dut)], updated_at=NOW)
    ticks: list[list[uuid.UUID]] = []

    with _cabling(ticks, succeeds={newer}):
        await _run_ticks(2, ticks)

    assert ticks[0] == stuck
    assert ticks[1][0] == newer
    assert _tick_taken(ticks, newer) == 2 <= 1 + math.ceil(BATCH / BATCH)
    assert (await _row(newer)).marker_is_null
    for rid in stuck:
        assert (await _row(rid)).pending_fork_prune_device_ids is not None


def _place(stuck_count: int, stuck_state: str, target_state: str) -> int:
    """The target's 1-based place in the reconciler's order for the seeded state."""
    if stuck_state == "attempted" and target_state == "never_attempted":
        return 1  # never-stamped rows are first, whatever the stamped ones hold
    return stuck_count + 1  # every stuck row is ahead of it


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck_count", [1, 19, 20, 21, 39, 40, 41])
@pytest.mark.parametrize("stuck_state", ["never_attempted", "attempted"])
@pytest.mark.parametrize("target_state", ["never_attempted", "attempted_after_the_stuck_rows"])
async def test_rows_that_keep_failing_delay_another_marker_by_at_most_ceil_s_over_20_ticks(
    stuck_count, stuck_state, target_state
):
    """S stuck rows, all with an older updated_at than the target (so the old order
    puts every one of them ahead of it), either never attempted or stamped long ago;
    the target never attempted, or stamped after every stuck row. The target is taken on
    tick ceil(p / 20) exactly, and never later than 1 + ceil(S / 20)."""
    oldest = NOW - timedelta(days=1)
    stamped_at = NOW - timedelta(hours=1)
    stuck = []
    for i in range(stuck_count):
        stuck.append(
            await _insert(
                pending=[str(uuid.uuid4())],
                updated_at=oldest + timedelta(seconds=i),
                attempted_at=stamped_at + timedelta(seconds=i)
                if stuck_state == "attempted"
                else None,
            )
        )
    target = await _insert(
        pending=[str(uuid.uuid4())],
        updated_at=NOW,
        attempted_at=stamped_at + timedelta(minutes=30)
        if target_state == "attempted_after_the_stuck_rows"
        else None,
    )
    bound = 1 + math.ceil(stuck_count / BATCH)
    ticks: list[list[uuid.UUID]] = []

    with _cabling(ticks, succeeds={target}):
        await _run_ticks(bound, ticks)

    expected = math.ceil(_place(stuck_count, stuck_state, target_state) / BATCH)
    assert _tick_taken(ticks, target) == expected
    assert expected <= bound
    assert (await _row(target)).marker_is_null


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [21, 40, 41, 60])
async def test_every_marked_row_is_taken_at_least_once_in_every_ceil_m_over_20_ticks(marked):
    """M rows that all keep failing: no row waits more than ceil(M / 20) ticks for its
    first turn or between two turns, and every tick still takes a full batch."""
    oldest = NOW - timedelta(days=1)
    rows = [
        await _insert(pending=[str(uuid.uuid4())], updated_at=oldest + timedelta(seconds=i))
        for i in range(marked)
    ]
    window = math.ceil(marked / BATCH)
    ticks: list[list[uuid.UUID]] = []

    with _cabling(ticks, succeeds=set()):
        await _run_ticks(3 * window, ticks)

    assert [len(taken) for taken in ticks] == [BATCH] * len(ticks)
    for rid in rows:
        turns = [n for n, taken in enumerate(ticks, start=1) if rid in taken]
        gaps = [b - a for a, b in zip([0, *turns], turns, strict=False)]
        assert turns and max(gaps) <= window, (rid, turns)
        assert len(ticks) - turns[-1] < window, (rid, turns)


# --- The stamp: on every branch, only on the rows taken, and nothing else --------------


def _sweep_cabling(status_code: int | None):
    """Cabling answering `status_code` to every prune, or unreachable when None."""
    if status_code is None:
        mock = AsyncMock(side_effect=RuntimeError("cabling down"))
    elif status_code == 200:
        mock = AsyncMock(return_value=_resp(200, _converged_body()))
    else:
        # A 404 is cabling's own "no fork", the only one that can converge.
        detail = "Fork not found" if status_code == 404 else "x"
        mock = AsyncMock(return_value=_resp(status_code, {"detail": detail}))
    return patch("app.services.reservation_service._cabling_fork_call", new=GivingPermits(mock))


# (status, stored marker, topology, cabling's answer or None for unreachable, the
#  prune helper raises out of the tick, marker after the tick: "kept" or "null")
_BRANCHES = {
    "attempt_fails_transport": (ReservationStatus.ACTIVE, "valid", False, None, False, "kept"),
    "attempt_fails_5xx": (ReservationStatus.ACTIVE, "valid", False, 503, False, "kept"),
    "attempt_404_fork_may_appear": (ReservationStatus.ACTIVE, "valid", True, 404, False, "kept"),
    "attempt_raises_out_of_the_tick": (
        ReservationStatus.ACTIVE,
        "valid",
        False,
        200,
        True,
        "kept",
    ),
    "attempt_converges": (ReservationStatus.ACTIVE, "valid", False, 200, False, "null"),
    "attempt_archived_409": (ReservationStatus.ACTIVE, "valid", False, 409, False, "null"),
    "attempt_final_404": (ReservationStatus.ACTIVE, "valid", False, 404, False, "null"),
    "terminal_clear": (ReservationStatus.COMPLETED, "valid", False, 200, False, "null"),
    "heal_json_null": (ReservationStatus.ACTIVE, "json_null", False, 200, False, "null"),
    "heal_corrupt": (ReservationStatus.ACTIVE, "corrupt", False, 200, False, "null"),
    "bad_entries_only": (ReservationStatus.ACTIVE, "bad_entries", False, 200, False, "null"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", sorted(_BRANCHES))
async def test_every_row_the_tick_takes_is_stamped_whatever_branch_follows(branch):
    """The stamp is written before the row is handled, so it is there after an attempt
    that fails, raises out of the tick, or converges, and after the heal, the terminal
    clear, and the bad-entry clear; each branch still ends with the marker it ended
    with before #1528. Where nothing else wrote the row, updated_at has not moved."""
    status, stored, with_topology, answer, raises, after = _BRANCHES[branch]
    long_ago = NOW - timedelta(days=2)
    marker = {"valid": [str(uuid.uuid4())], "bad_entries": ["not-a-uuid"]}.get(stored)
    rid = await _insert(
        status,
        pending=marker or [str(uuid.uuid4())],
        topology_id=uuid.uuid4() if with_topology else None,
        updated_at=long_ago,
    )
    if stored in ("json_null", "corrupt"):
        async with TestSessionLocal() as db:
            raw = "null" if stored == "json_null" else '{"k": 1}'
            await db.execute(
                update(Reservation)
                .where(Reservation.id == rid)
                .values(
                    pending_fork_prune_device_ids=literal(raw, Text),
                    updated_at=long_ago,
                )
            )
            await db.commit()
    assert await _selected() == [rid]
    before_tick = datetime.now(timezone.utc)

    with _sweep_cabling(answer):
        if raises:
            with (
                patch(
                    "app.tasks.expiration._prune_removed_devices_from_fork_best_effort",
                    new=AsyncMock(side_effect=RuntimeError("raised out of the tick")),
                ),
                pytest.raises(RuntimeError, match="raised out of the tick"),
            ):
                await _run_pending_prune_reconcile()
        else:
            await _run_pending_prune_reconcile()

    row = await _row(rid)
    assert _naive(before_tick) <= _naive(row.pending_fork_prune_attempted_at)
    assert _naive(row.pending_fork_prune_attempted_at) <= _naive(datetime.now(timezone.utc))
    assert row.marker_is_null is (after == "null")
    if after == "kept":
        assert row.pending_fork_prune_device_ids == marker
        assert _naive(row.updated_at) == _naive(long_ago)


@pytest.mark.asyncio
async def test_only_the_rows_the_tick_takes_are_stamped():
    """25 marked rows and one unmarked: the 20 taken carry a stamp of this tick, each no
    earlier than the one before it (its attempt stamps it again); the five
    past the cap and the unmarked row are not written at all."""
    oldest = NOW - timedelta(days=1)
    marked = [
        await _insert(pending=[str(uuid.uuid4())], updated_at=oldest + timedelta(seconds=i))
        for i in range(BATCH + 5)
    ]
    unmarked = await _insert(pending=None, updated_at=oldest)
    ticks: list[list[uuid.UUID]] = []

    with _cabling(ticks, succeeds=set()):
        await _run_ticks(1, ticks)

    stamps = {rid: (await _row(rid)).pending_fork_prune_attempted_at for rid in marked}
    assert ticks == [marked[:BATCH]]
    taken = [stamps[rid] for rid in marked[:BATCH]]
    assert None not in taken and taken == sorted(taken)
    assert [stamps[rid] for rid in marked[BATCH:]] == [None] * 5
    untouched = await _row(unmarked)
    assert untouched.pending_fork_prune_attempted_at is None
    assert _naive(untouched.updated_at) == _naive(oldest)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [ReservationStatus.ACTIVE, ReservationStatus.PENDING, ReservationStatus.CANCELLED],
)
async def test_the_stamp_writes_its_column_alone_and_leaves_updated_at(status):
    """The stamp sets the attempt time and nothing else: the status, the marker, and
    updated_at (which the model's onupdate would otherwise move) are as they were, and
    no other row is written."""
    long_ago = NOW - timedelta(days=3)
    marker = [str(uuid.uuid4())]
    rid = await _insert(status, pending=marker, updated_at=long_ago)
    other = await _insert(pending=[str(uuid.uuid4())], updated_at=long_ago)
    when = NOW - timedelta(minutes=5)

    assert await _stamp_pending_prune_attempt(rid, when) is True

    row = await _row(rid)
    assert _naive(row.pending_fork_prune_attempted_at) == _naive(when)
    assert _naive(row.updated_at) == _naive(long_ago)
    assert row.status == status
    assert row.pending_fork_prune_device_ids == marker
    bystander = await _row(other)
    assert bystander.pending_fork_prune_attempted_at is None
    assert _naive(bystander.updated_at) == _naive(long_ago)


@pytest.mark.asyncio
async def test_the_stamp_is_one_update_of_its_column_keyed_by_id():
    """The statement the stamp sends: one UPDATE that sets the stamp and assigns
    updated_at to itself (no new value), keyed by id, reading nothing first. Only a stamp
    that is not later already is written over (RES-FORK-26)."""
    rid = await _insert(pending=[str(uuid.uuid4())])
    sent: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        sent.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await _stamp_pending_prune_attempt(rid, NOW) is True
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert sent == [
        "UPDATE reservations SET updated_at=reservations.updated_at,"
        " pending_fork_prune_attempted_at=? WHERE reservations.id = ? AND"
        " (reservations.pending_fork_prune_attempted_at IS NULL OR"
        " reservations.pending_fork_prune_attempted_at < ?)"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("ahead", [timedelta(0), timedelta(microseconds=1), timedelta(days=1)])
async def test_the_stamp_never_moves_back(ahead):
    """An attempt that began after the tick did, or before the clock was set back, holds
    a stamp no other attempt may ever be given (RES-FORK-26)."""
    rid = await _insert(pending=[str(uuid.uuid4())], attempted_at=NOW + ahead)
    assert await _stamp_pending_prune_attempt(rid, NOW) is False
    assert _naive((await _row(rid)).pending_fork_prune_attempted_at) == _naive(NOW + ahead)


@pytest.mark.asyncio
async def test_a_status_cas_committed_between_the_select_and_the_stamp_survives_it():
    """The row is written by status compare-and-swaps too. One that commits after the
    reconciler's SELECT and before its stamp (here a cancel) keeps its status and its
    updated_at: the stamp writes neither, so it cannot put back what it selected."""
    long_ago = NOW - timedelta(days=1)
    rid = await _insert(pending=[str(uuid.uuid4())], updated_at=long_ago)
    real_stamp = _stamp_pending_prune_attempt
    cas_updated_at: list[datetime] = []

    async def cancel_then_stamp(reservation_id, attempted_at):
        async with TestSessionLocal() as db:
            assert await _claim_status_transition(
                db,
                reservation_id,
                (ReservationStatus.ACTIVE,),
                ReservationStatus.CANCELLED,
                ended_at=datetime.now(timezone.utc),
            )
            await db.commit()
        cas_updated_at.append((await _row(reservation_id)).updated_at)
        return await real_stamp(reservation_id, attempted_at)

    ticks: list[list[uuid.UUID]] = []
    with (
        _cabling(ticks, succeeds=set()),
        patch(
            "app.tasks.expiration._stamp_pending_prune_attempt",
            new=AsyncMock(side_effect=cancel_then_stamp),
        ),
    ):
        await _run_ticks(1, ticks)

    row = await _row(rid)
    assert row.status == ReservationStatus.CANCELLED
    assert _naive(cas_updated_at[0]) != _naive(long_ago), "the CAS moved updated_at"
    assert row.updated_at == cas_updated_at[0]
    assert row.pending_fork_prune_attempted_at is not None


@pytest.mark.asyncio
async def test_a_failed_stamp_is_logged_and_the_row_is_still_attempted(caplog):
    """Best-effort: a stamp that cannot be written logs a fixed action at ERROR and
    returns False, and the reconciler goes on to attempt the row."""
    caplog.set_level("ERROR", logger="app.services.reservation_service")
    rid = await _insert(pending=[str(uuid.uuid4())])

    def broken_session():
        raise RuntimeError("database unavailable")

    with patch("app.services.reservation_service.AsyncSessionLocal", new=broken_session):
        assert await _stamp_pending_prune_attempt(rid, NOW) is False
    records = [
        r
        for r in caplog.records
        if getattr(r, "action", "") == "reservation_fork_prune_attempt_stamp_failed"
    ]
    assert [(r.levelname, r.reservation_id) for r in records] == [("ERROR", str(rid))]

    ticks: list[list[uuid.UUID]] = []
    with (
        _cabling(ticks, succeeds={rid}),
        patch(
            "app.tasks.expiration._stamp_pending_prune_attempt",
            new=AsyncMock(return_value=False),
        ),
    ):
        await _run_ticks(1, ticks)
    assert ticks == [[rid]]
    assert (await _row(rid)).marker_is_null


# --- The order: total, never-stamped first, spelled for Postgres -----------------------


@pytest.mark.asyncio
async def test_the_order_is_attempt_time_nulls_first_then_updated_at_then_id():
    """Never-stamped rows come first (by updated_at), then stamped rows by stamp; a tie
    on the stamp falls to updated_at and a tie on both to id, so the order is total.
    One never-stamped row has an updated_at newer than every stamped row's, and one
    stamped row's updated_at is the oldest of all: neither moves out of its group. The
    rows tied on both are inserted in descending id order, so an order without the id
    tie-break returns them in insertion order and fails."""
    t = NOW - timedelta(days=1)
    s0, s1 = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    never_new = await _insert(pending=["a"], updated_at=t + timedelta(hours=5))
    never_old = await _insert(pending=["a"], updated_at=t + timedelta(hours=1))
    earliest_stamp = await _insert(
        pending=["a"], updated_at=t + timedelta(hours=9), attempted_at=s0
    )
    tie_late = await _insert(pending=["a"], updated_at=t, attempted_at=s1)
    tie_on_both = sorted((uuid.uuid4() for _ in range(3)), reverse=True)
    for rid in tie_on_both:
        await _insert(pending=["a"], updated_at=t - timedelta(hours=1), attempted_at=s1, rid=rid)

    assert await _selected() == [
        never_old,
        never_new,
        earliest_stamp,
        *sorted(tie_on_both),
        tie_late,
    ]


def test_the_statement_spells_nulls_first_for_postgres():
    """Postgres sorts NULLs LAST on ASC, which would put every never-attempted row
    behind the stuck ones. SQLite sorts them first anyway, so the SQLite order test
    cannot see the clause go; this pins it in the per-PR suite."""
    sql = " ".join(str(_pending_prune_stmt().compile(dialect=postgresql.dialect())).split())

    assert sql.endswith(
        "WHERE reservations.pending_fork_prune_device_ids IS NOT NULL"
        " ORDER BY reservations.pending_fork_prune_attempted_at ASC NULLS FIRST,"
        " reservations.updated_at, reservations.id"
        " LIMIT %(param_1)s::INTEGER"
    )
