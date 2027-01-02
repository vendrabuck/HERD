"""A reservation records its real end (issue #1938, RES-STATUS-4).

The invariant: a reservation that enters COMPLETED, CANCELLED, or FAILED has
`ended_at` set by the same conditional UPDATE that made the transition, with the
clock its caller read before the claim; a live row's `ended_at` is NULL; a lost claim
writes nothing. `_claim_status_transition` is the one writer.

This file proves it three ways:

- the helper's contract, for every target status: a terminal target needs a time
  and writes it, a live target refuses one and writes none, both refusals before any
  statement, and a lost claim keeps the winner's value;
- every one of the seven terminal sites stores its own clock (a different instant per
  module, so a site that wrote another clock fails), and every non-terminal site
  leaves the column NULL. The cancel and the sweep run on a clock that moves 1 ms on
  every read, so a cancel stores the read it made before its first attempt, also when
  that attempt loses and a second one wins, and the sweep stores the cycle's first
  read, the instant its rows were selected against, not a later one;
- an AST enumeration over `app/`: every call of a claim helper, however it is
  spelled, is classified; every terminal claim passes a time, no live claim passes
  one, and nothing but the helper writes the column in any form the scan names (its
  docstring states the forms and the limits). Its fixtures attack it in both
  directions: each write form and each way of skipping the time must fail it; the
  service's own claims and reads, and honest code that only names the column, must
  pass it.

The sites run against app.database's engine (the expiration cycle opens its own
AsyncSessionLocal on it), as test_purpose_classify_marker.py does.
"""

from __future__ import annotations

import ast
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, engine
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services.reservation_service import (
    CLAIM_LIVE_TAKES_NO_ENDED_AT,
    CLAIM_TERMINAL_NEEDS_ENDED_AT,
    _claim_provision_transition,
    _claim_status_transition,
    apply_provision_result,
    cancel_reservation,
    create_reservation,
    release_reservation,
    update_reservation,
)
from app.tasks.expiration import _run_expiration_cycle
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

SVC = "app.services.reservation_service"
EXP = "app.tasks.expiration"
USER_ID = uuid.uuid4()

TERMINAL = [ReservationStatus.COMPLETED, ReservationStatus.CANCELLED, ReservationStatus.FAILED]
LIVE = [ReservationStatus.PENDING, ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE]


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561). The two module
    clocks are distinct instants, both a few seconds from the real one and neither
    equal to any row's start or end, so a stored value names the clock it came from."""
    global NOW, SERVICE_CLOCK, SWEEP_CLOCK
    NOW = datetime.now(timezone.utc).replace(microsecond=0)
    SERVICE_CLOCK = NOW + timedelta(seconds=7, microseconds=111)
    SWEEP_CLOCK = NOW + timedelta(seconds=13, microseconds=222)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _frozen(at: datetime) -> type[datetime]:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return at if tz is not None else at.replace(tzinfo=None)

    return _Frozen


def _advancing(start: datetime) -> tuple[type[datetime], list[datetime]]:
    """A clock that moves 1 ms on every read; the list records each value it gave, in
    order, so a test can name the read a stored value came from."""
    reads: list[datetime] = []

    class _Advancing(datetime):
        @classmethod
        def now(cls, tz=None):
            at = start + timedelta(milliseconds=len(reads))
            reads.append(at)
            return at if tz is not None else at.replace(tzinfo=None)

    return _Advancing, reads


def _service_clock():
    return patch(f"{SVC}.datetime", _frozen(SERVICE_CLOCK))


def _sweep_clock():
    return patch(f"{EXP}.datetime", _frozen(SWEEP_CLOCK))


def _naive_utc(value: datetime | None) -> datetime | None:
    """SQLite (the test backend) drops tzinfo on the round trip; compare naive UTC."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def _insert(
    status: ReservationStatus,
    *,
    start_offset_h: float = -1,
    end_offset_h: float = 2,
    dynamic: bool = False,
    updated_at: datetime | None = None,
    provision_started_at: datetime | None = None,
    ended_at: datetime | None = None,
) -> uuid.UUID:
    res = Reservation(
        user_id=USER_ID,
        owner_name="owner",
        device_ids=[str(uuid.uuid4())],
        topology_type=TopologyType.PHYSICAL,
        purpose="t",
        start_time=NOW + timedelta(hours=start_offset_h),
        end_time=NOW + timedelta(hours=end_offset_h),
        status=status,
        provision_started_at=provision_started_at,
        ended_at=ended_at,
    )
    if dynamic:
        res.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
    if updated_at is not None:
        res.updated_at = updated_at
    async with TestSessionLocal() as db:
        db.add(res)
        await db.commit()
        return res.id


async def _row(rid: uuid.UUID) -> tuple[ReservationStatus, datetime | None]:
    async with TestSessionLocal() as db:
        res = await db.get(Reservation, rid)
        return res.status, _naive_utc(res.ended_at)


# --- The helper's contract ------------------------------------------------------------


@pytest.mark.parametrize("target", TERMINAL, ids=lambda s: s.value)
async def test_a_claim_into_each_terminal_status_writes_the_time_it_is_given(target):
    rid = await _insert(ReservationStatus.ACTIVE)
    async with TestSessionLocal() as db:
        won = await _claim_status_transition(
            db, rid, (ReservationStatus.ACTIVE,), target, ended_at=SERVICE_CLOCK
        )
        await db.commit()
    assert won is True
    assert await _row(rid) == (target, _naive_utc(SERVICE_CLOCK))


@pytest.mark.parametrize("target", TERMINAL, ids=lambda s: s.value)
async def test_a_claim_into_a_terminal_status_without_a_time_is_refused_before_any_statement(
    target,
):
    rid = await _insert(ReservationStatus.ACTIVE)
    statements: list[str] = []

    def _record(conn, cursor, statement, *args):
        statements.append(statement)

    async with TestSessionLocal() as db:
        event.listen(engine.sync_engine, "before_cursor_execute", _record)
        try:
            with pytest.raises(ValueError) as raised:
                await _claim_status_transition(db, rid, (ReservationStatus.ACTIVE,), target)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _record)
    assert str(raised.value) == CLAIM_TERMINAL_NEEDS_ENDED_AT
    assert str(raised.value) == "a transition into a terminal status needs ended_at"
    assert statements == []
    assert await _row(rid) == (ReservationStatus.ACTIVE, None)


@pytest.mark.parametrize("target", LIVE, ids=lambda s: s.value)
async def test_a_claim_into_a_live_status_with_a_time_is_refused_before_any_statement(target):
    rid = await _insert(ReservationStatus.PENDING_PROVISION)
    statements: list[str] = []

    def _record(conn, cursor, statement, *args):
        statements.append(statement)

    async with TestSessionLocal() as db:
        event.listen(engine.sync_engine, "before_cursor_execute", _record)
        try:
            with pytest.raises(ValueError) as raised:
                await _claim_status_transition(
                    db, rid, (ReservationStatus.PENDING_PROVISION,), target, ended_at=SERVICE_CLOCK
                )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _record)
    assert str(raised.value) == CLAIM_LIVE_TAKES_NO_ENDED_AT
    assert str(raised.value) == "only a transition into a terminal status takes ended_at"
    assert statements == []
    assert await _row(rid) == (ReservationStatus.PENDING_PROVISION, None)


@pytest.mark.parametrize("target", LIVE, ids=lambda s: s.value)
async def test_a_claim_into_a_live_status_leaves_ended_at_null(target):
    rid = await _insert(ReservationStatus.PENDING_PROVISION)
    async with TestSessionLocal() as db:
        won = await _claim_status_transition(
            db, rid, (ReservationStatus.PENDING_PROVISION,), target
        )
        await db.commit()
    assert won is True
    assert await _row(rid) == (target, None)


@pytest.mark.parametrize("loser", TERMINAL, ids=lambda s: s.value)
async def test_a_lost_claim_keeps_the_winners_time(loser):
    """The winner completes the row at one instant; a second terminal claim from the
    status the row has left, with a later instant, matches nothing and writes nothing.
    A claim from the terminal status itself is not made by any site, and the row is
    never a winner again."""
    rid = await _insert(ReservationStatus.ACTIVE)
    async with TestSessionLocal() as db:
        assert await _claim_status_transition(
            db,
            rid,
            (ReservationStatus.ACTIVE,),
            ReservationStatus.COMPLETED,
            ended_at=SERVICE_CLOCK,
        )
        await db.commit()
    async with TestSessionLocal() as db:
        lost = await _claim_status_transition(db, rid, tuple(LIVE), loser, ended_at=SWEEP_CLOCK)
        await db.commit()
    assert lost is False
    assert await _row(rid) == (ReservationStatus.COMPLETED, _naive_utc(SERVICE_CLOCK))


async def test_the_provision_wrapper_passes_the_time_through_and_refuses_the_same_mistakes():
    failed = await _insert(ReservationStatus.PENDING_PROVISION)
    active = await _insert(ReservationStatus.PENDING_PROVISION)
    async with TestSessionLocal() as db:
        assert await _claim_provision_transition(
            db, failed, ReservationStatus.FAILED, ended_at=SERVICE_CLOCK
        )
        assert await _claim_provision_transition(db, active, ReservationStatus.ACTIVE)
        with pytest.raises(ValueError, match=f"^{CLAIM_TERMINAL_NEEDS_ENDED_AT}$"):
            await _claim_provision_transition(db, active, ReservationStatus.FAILED)
        with pytest.raises(ValueError, match=f"^{CLAIM_LIVE_TAKES_NO_ENDED_AT}$"):
            await _claim_provision_transition(
                db, active, ReservationStatus.PENDING, ended_at=SERVICE_CLOCK
            )
        await db.commit()
    assert await _row(failed) == (ReservationStatus.FAILED, _naive_utc(SERVICE_CLOCK))
    assert await _row(active) == (ReservationStatus.ACTIVE, None)


# --- The seven terminal sites, each with its own clock --------------------------------


def _inventory_seams(*, exclusive: bool, fail_flip: bool):
    """create_reservation's inventory seams: every device AVAILABLE with the given
    exclusive flag; the RESERVED batch raises when `fail_flip`. Records every write."""
    calls: list[tuple[list[str], str]] = []

    async def fetch(ids, token):
        return [
            {
                "id": str(i),
                "name": f"d-{str(i)[:4]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": exclusive,
            }
            for i in ids
        ]

    async def update(ids, status, number):
        calls.append(([str(i) for i in ids], status))
        if status == "RESERVED" and fail_flip:
            raise RuntimeError("inventory down")
        return list(ids)

    async def once(fn, **_):
        return await fn()

    return calls, (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._update_device_statuses", new=update),
        patch(f"{SVC}.retry_with_backoff", new=once),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
    )


def _body(*, start_offset_s: float = 0) -> ReservationCreate:
    start = datetime.now(timezone.utc) + timedelta(seconds=start_offset_s)
    return ReservationCreate(
        device_ids=[uuid.uuid4()],
        purpose="t",
        start_time=start,
        end_time=start + timedelta(hours=1),
    )


async def _only_row() -> tuple[ReservationStatus, datetime | None]:
    async with TestSessionLocal() as db:
        res = (await db.execute(select(Reservation))).scalar_one()
        return res.status, _naive_utc(res.ended_at)


async def test_site_create_flip_failure_stores_the_create_clock():
    _, seams = _inventory_seams(exclusive=True, fail_flip=True)
    with seams[0], seams[1], seams[2], seams[3], seams[4], _service_clock():
        with pytest.raises(RuntimeError, match="Failed to reserve devices"):
            async with TestSessionLocal() as db:
                await create_reservation(db, _body(), USER_ID, "tok")
    assert await _only_row() == (ReservationStatus.FAILED, _naive_utc(SERVICE_CLOCK))


async def test_site_provision_result_failure_stores_the_callback_clock():
    rid = await _insert(ReservationStatus.PENDING_PROVISION, dynamic=True)
    with (
        patch(f"{SVC}._release_exclusive_devices_best_effort", AsyncMock()),
        patch(f"{SVC}._archive_reservation_fork_best_effort", AsyncMock()),
        _service_clock(),
    ):
        async with TestSessionLocal() as db:
            _, applied = await apply_provision_result(
                db, rid, succeeded=False, device_ids=[], error="boom"
            )
    assert applied is True
    assert await _row(rid) == (ReservationStatus.FAILED, _naive_utc(SERVICE_CLOCK))


def _recording_claim(reads: list[datetime], *, move_to: ReservationStatus | None = None):
    """Wraps the real claim. Each attempt is recorded as (clock reads made before it,
    the time it passed, won). With `move_to`, a second session moves the row there just
    before the first attempt, so that attempt loses and the cancel re-reads and tries
    again from the new status."""
    attempts: list[tuple[int, datetime | None, bool]] = []

    async def claim(db, reservation_id, expected, new_status, *, ended_at=None):
        reads_before = len(reads)
        if move_to is not None and not attempts:
            async with TestSessionLocal() as other:
                await other.execute(
                    update(Reservation)
                    .where(Reservation.id == reservation_id)
                    .values(status=move_to)
                )
                await other.commit()
        won = await _claim_status_transition(
            db, reservation_id, expected, new_status, ended_at=ended_at
        )
        attempts.append((reads_before, ended_at, won))
        return won

    return claim, attempts


async def _cancel_on_an_advancing_clock(
    rid: uuid.UUID, *, move_to: ReservationStatus | None = None
) -> tuple[list[datetime], list[tuple[int, datetime | None, bool]]]:
    clock, reads = _advancing(SERVICE_CLOCK)
    claim, attempts = _recording_claim(reads, move_to=move_to)
    with (
        patch(f"{SVC}._fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch(f"{SVC}._archive_reservation_fork_best_effort", AsyncMock()),
        patch(f"{SVC}._claim_status_transition", new=claim),
        patch(f"{SVC}.datetime", clock),
    ):
        async with TestSessionLocal() as db:
            await cancel_reservation(db, rid, USER_ID)
    return reads, attempts


@pytest.mark.parametrize("leaving", LIVE, ids=lambda s: s.value)
async def test_site_cancel_from_each_live_status_stores_the_request_clock(leaving):
    """On a clock that moves on every read, the stored end is the read the cancel made
    before its claim, and the claim passed that same instant."""
    rid = await _insert(leaving)
    reads, attempts = await _cancel_on_an_advancing_clock(rid)
    assert [won for *_, won in attempts] == [True]
    reads_before, passed, _ = attempts[0]
    assert reads_before >= 1
    assert passed == reads[reads_before - 1]
    assert await _row(rid) == (ReservationStatus.CANCELLED, _naive_utc(passed))


@pytest.mark.parametrize(
    ("loaded", "moved_to"),
    [
        (ReservationStatus.PENDING, ReservationStatus.PENDING_PROVISION),
        (ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE),
    ],
    ids=["PENDING-moved-to-PENDING_PROVISION", "PENDING_PROVISION-moved-to-ACTIVE"],
)
async def test_site_cancel_that_loses_its_first_attempt_stores_the_clock_read_before_it(
    loaded, moved_to
):
    """RES-CANCEL-5 and RES-STATUS-4: a cancel reads its clock once, before its first
    attempt. The row moves forward to another live status before that attempt, which
    loses; the second attempt wins and passes the same instant, so the stored end is
    the read made before the first attempt, never a later read."""
    rid = await _insert(loaded)
    reads, attempts = await _cancel_on_an_advancing_clock(rid, move_to=moved_to)
    assert [won for *_, won in attempts] == [False, True]
    reads_before, _, _ = attempts[0]
    assert reads_before >= 1
    read_before_first = reads[reads_before - 1]
    assert [passed for _, passed, _ in attempts] == [read_before_first, read_before_first]
    assert await _row(rid) == (ReservationStatus.CANCELLED, _naive_utc(read_before_first))


async def test_site_cancel_of_a_row_that_has_not_started_stores_a_time_before_its_start():
    """A cancel before the window opens: the real end is before start_time, which the
    report counts as zero hours (test_report_real_end.py)."""
    rid = await _insert(ReservationStatus.PENDING, start_offset_h=24, end_offset_h=26)
    with (
        patch(f"{SVC}._archive_reservation_fork_best_effort", AsyncMock()),
        _service_clock(),
    ):
        async with TestSessionLocal() as db:
            await cancel_reservation(db, rid, USER_ID)
    async with TestSessionLocal() as db:
        res = await db.get(Reservation, rid)
    assert res.status == ReservationStatus.CANCELLED
    assert _naive_utc(res.ended_at) == _naive_utc(SERVICE_CLOCK)
    assert _naive_utc(res.ended_at) < _naive_utc(res.start_time)


async def test_site_release_stores_the_request_clock_before_end_time():
    rid = await _insert(ReservationStatus.ACTIVE)
    with (
        patch(f"{SVC}._fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch(f"{SVC}._archive_reservation_fork_best_effort", AsyncMock()),
        _service_clock(),
    ):
        async with TestSessionLocal() as db:
            await release_reservation(db, rid, USER_ID)
    async with TestSessionLocal() as db:
        res = await db.get(Reservation, rid)
    assert res.status == ReservationStatus.COMPLETED
    assert _naive_utc(res.ended_at) == _naive_utc(SERVICE_CLOCK)
    assert _naive_utc(res.ended_at) < _naive_utc(res.end_time)


def _sweep_seams():
    return (
        patch(f"{EXP}._fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch(f"{SVC}._update_device_statuses", AsyncMock()),
        patch(f"{EXP}._archive_reservation_fork_best_effort", AsyncMock()),
        patch(f"{EXP}._release_exclusive_devices_best_effort", AsyncMock()),
        patch(f"{EXP}._create_reservation_fork_best_effort", AsyncMock()),
    )


async def test_the_sweeps_three_terminal_sites_store_the_cycle_clock():
    """Auto-complete (RES-SWEEP-4), the elapsed-window failure (RES-SWEEP-3), and the
    dynamic timeout failure (RES-SWEEP-6) in one cycle, each storing the cycle's `now`,
    the instant the rows were selected against: at or after each row's end_time for
    the first two. The clock moves 1 ms on every read, and the cycle's `now` is its
    first read, so a site that read the clock again would store a later instant."""
    completed = await _insert(ReservationStatus.ACTIVE, start_offset_h=-3, end_offset_h=-1)
    elapsed = await _insert(ReservationStatus.PENDING, start_offset_h=-3, end_offset_h=-1)
    timed_out = await _insert(
        ReservationStatus.PENDING_PROVISION,
        dynamic=True,
        provision_started_at=NOW - timedelta(hours=1),
    )
    clock, reads = _advancing(SWEEP_CLOCK)
    s = _sweep_seams()
    with s[0], s[1], s[2], s[3], s[4], patch(f"{EXP}.datetime", clock):
        await _run_expiration_cycle()
    selected_at = _naive_utc(reads[0])
    assert await _row(completed) == (ReservationStatus.COMPLETED, selected_at)
    assert await _row(elapsed) == (ReservationStatus.FAILED, selected_at)
    assert await _row(timed_out) == (ReservationStatus.FAILED, selected_at)


# --- Every non-terminal site leaves the column NULL -----------------------------------


@pytest.mark.parametrize(
    ("start_offset_s", "exclusive", "expected"),
    [
        (7200, True, ReservationStatus.PENDING),
        (0, False, ReservationStatus.ACTIVE),
        (0, True, ReservationStatus.ACTIVE),
    ],
    ids=["scheduled", "no-exclusive-device", "after-the-flip"],
)
async def test_create_into_a_live_status_leaves_ended_at_null(start_offset_s, exclusive, expected):
    _, seams = _inventory_seams(exclusive=exclusive, fail_flip=False)
    with seams[0], seams[1], seams[2], seams[3], seams[4], _service_clock():
        async with TestSessionLocal() as db:
            await create_reservation(db, _body(start_offset_s=start_offset_s), USER_ID, "tok")
    assert await _only_row() == (expected, None)


async def test_create_of_a_dynamic_booking_and_its_successful_callback_leave_ended_at_null():
    rid = await _insert(ReservationStatus.PENDING_PROVISION, dynamic=True)
    with patch(f"{SVC}._create_reservation_fork_best_effort", AsyncMock()), _service_clock():
        async with TestSessionLocal() as db:
            _, applied = await apply_provision_result(
                db, rid, succeeded=True, device_ids=[], error=None
            )
    assert applied is True
    assert await _row(rid) == (ReservationStatus.ACTIVE, None)


async def test_the_sweeps_live_sites_leave_ended_at_null():
    """The claim (PENDING to PENDING_PROVISION, the one ORM status set), the scheduled
    activation that follows it (to ACTIVE), and the restart backstop (PENDING_PROVISION
    back to PENDING) in one cycle."""
    activated = await _insert(ReservationStatus.PENDING, start_offset_h=-0.5, end_offset_h=2)
    reverted = await _insert(
        ReservationStatus.PENDING_PROVISION, provision_started_at=NOW - timedelta(hours=1)
    )
    s = _sweep_seams()
    with s[0], s[1], s[2], s[3], s[4], _sweep_clock():
        await _run_expiration_cycle()
    assert await _row(activated) == (ReservationStatus.ACTIVE, None)
    assert await _row(reverted) == (ReservationStatus.PENDING, None)


@pytest.mark.parametrize("status", [ReservationStatus.ACTIVE, ReservationStatus.PENDING])
async def test_a_patch_same_status_claim_leaves_ended_at_null(status):
    later = status == ReservationStatus.PENDING
    rid = await _insert(status, start_offset_h=5 if later else -1, end_offset_h=7 if later else 2)
    with _service_clock():
        async with TestSessionLocal() as db:
            await update_reservation(db, rid, USER_ID, ReservationUpdate(purpose="edited"), "tok")
    assert await _row(rid) == (status, None)


# --- The AST guard ---------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parents[1] / "app"
# The module, relative to APP_DIR, that defines the claim helpers: only their
# module-level definitions there are exempt from the scan.
HELPER_HOME = "services/reservation_service.py"
_TERMINAL_NAMES = {s.value for s in TERMINAL}
_HELPERS = {"_claim_status_transition", "_claim_provision_transition"}
_COLUMN = "ended_at"
# Methods whose arguments set column values: SQLAlchemy's statement builders and the
# Session's bulk mapping writers.
_VALUE_METHODS = {
    "values",
    "ordered_values",
    "from_select",
    "on_conflict_do_update",
    "bulk_insert_mappings",
    "bulk_update_mappings",
}
# Functions that set, or mark as changed, one named attribute of an object.
_ATTRIBUTE_SETTERS = {"setattr", "set_attribute", "flag_modified"}
# The raw-SQL entry points. The service uses neither today; a plain string passed to
# `execute` is refused by SQLAlchemy 2, so that is not one.
_RAW_SQL = {"text", "exec_driver_sql"}
_SQL_WRITE_WORD = re.compile(r"\b(?:UPDATE|INSERT|COPY)\b", re.IGNORECASE)
_SQL_COLUMN_WORD = re.compile(rf"\b{_COLUMN}\b", re.IGNORECASE)


def _status_attrs(node: ast.AST) -> set[str]:
    return {
        n.attr
        for n in ast.walk(node)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and n.value.id == "ReservationStatus"
    }


def _callee(func: ast.AST) -> str | None:
    """The name a call is spelled with: `f(...)` and `anything.f(...)` both give `f`."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _mentions_column(node: ast.AST) -> bool:
    """An attribute named `ended_at` (`Reservation.ended_at`, `table.c.ended_at`), the
    string `"ended_at"`, or a keyword argument `ended_at=` anywhere inside `node`."""
    return any(
        (isinstance(n, ast.Attribute) and n.attr == _COLUMN)
        or (isinstance(n, ast.Constant) and n.value == _COLUMN)
        or (isinstance(n, ast.keyword) and n.arg == _COLUMN)
        for n in ast.walk(node)
    )


def _inputs(call: ast.Call) -> list[ast.AST]:
    return [*call.args, *call.keywords]


def _value_inputs(call: ast.Call) -> list[ast.AST] | None:
    """The arguments of `call` that can carry a column value, or None when the call
    is none of the writers: every argument of a `_VALUE_METHODS` method, of a
    `Reservation(...)` construction, and of an `_ATTRIBUTE_SETTERS` function, and every
    argument of an `.execute(...)` after its statement (the parameters, which for an
    `update()` or `insert()` with no values are the rows it writes)."""
    name = _callee(call.func)
    if isinstance(call.func, ast.Attribute) and name in _VALUE_METHODS:
        return _inputs(call)
    if name == "Reservation" or name in _ATTRIBUTE_SETTERS:
        return _inputs(call)
    if isinstance(call.func, ast.Attribute) and name == "execute":
        return [*call.args[1:], *call.keywords]
    return None


def _store_targets(target: ast.AST):
    """The single targets an assignment stores into, through tuple and list unpacking."""
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _store_targets(elt)
    elif isinstance(target, ast.Starred):
        yield from _store_targets(target.value)
    else:
        yield target


def _sql_text(call: ast.Call) -> str:
    """Every string literal in the call's arguments, in source order, joined: an
    f-string's literal parts and a `+` concatenation of literals read as one text."""
    pieces = [
        n
        for arg in _inputs(call)
        for n in ast.walk(arg)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    pieces.sort(key=lambda n: (n.lineno, n.col_offset))
    return "".join(n.value for n in pieces)


@dataclass
class _Scope:
    name: str
    # Names bound, here or by tuple unpacking, to an expression naming a terminal
    # status (apply_provision_result's `target = ACTIVE if succeeded else FAILED`).
    terminal_names: set[str]
    # Names this function passes as an argument that carries column values (the
    # helper's own `.values(**values)`), so what is put into them is a write.
    flowing: set[str]
    exempt: bool


def _scope_facts(body: ast.AST) -> tuple[set[str], set[str]]:
    terminal: set[str] = set()
    flowing: set[str] = set()
    for node in ast.walk(body):
        if isinstance(node, ast.Assign) and _status_attrs(node.value) & _TERMINAL_NAMES:
            for target in node.targets:
                terminal |= {t.id for t in _store_targets(target) if isinstance(t, ast.Name)}
        elif (
            isinstance(node, (ast.AnnAssign, ast.NamedExpr))
            and node.value is not None
            and _status_attrs(node.value) & _TERMINAL_NAMES
            and isinstance(node.target, ast.Name)
        ):
            terminal.add(node.target.id)
        elif isinstance(node, ast.Call):
            for arg in _value_inputs(node) or []:
                value = arg.value if isinstance(arg, (ast.keyword, ast.Starred)) else arg
                if isinstance(value, ast.Name):
                    flowing.add(value.id)
    return terminal, flowing


class _EndedAtScan(ast.NodeVisitor):
    """Walks one module of `services/reservations/app/`; each finding is keyed by its
    innermost enclosing function. Everything inside the module-level definitions of
    the two claim helpers in `HELPER_HOME` is exempt; a function of the same name
    anywhere else, nested or in another module, is scanned like any other.

    Claims. Every call whose function is a name or an attribute ending in a claim
    helper's name (`_claim_status_transition(...)`, `svc._claim_status_transition(...)`)
    is classified by its target status: a literal `ReservationStatus.<X>`; a bare name
    the enclosing function binds, directly or by tuple unpacking, to an expression
    naming a terminal status, which may be terminal; any other bare name, read as live
    (PATCH's `observed_status`). Any other target form, and a claim with `*` or `**`
    arguments, is an offence, so a new shape is looked at rather than guessed. A
    terminal or may-be-terminal claim must pass `ended_at=` with a value that is not
    the literal None, and is counted; a live claim must not pass `ended_at`. A helper's
    name used any other way (an alias, a callback, an import under another name, the
    exact name as a string) is an offence, so no call escapes the classification; an
    import under its own name is not.

    Writes of the column, each an offence outside the helpers:
    - a mention of the column (an attribute named `ended_at`, the string `"ended_at"`,
      or a keyword `ended_at=`) anywhere in the arguments of `.values`,
      `.ordered_values`, `.from_select`, `.on_conflict_do_update`,
      `.bulk_insert_mappings`, `.bulk_update_mappings`, a `Reservation(...)`
      construction (keyword or `**` dict), `setattr`, `set_attribute`, or
      `flag_modified`, or in the parameters `.execute(...)` takes after its statement
      (a bulk UPDATE or INSERT by rows);
    - an assignment (plain, tuple-unpacked, augmented, or annotated) or a `del` whose
      target is an attribute named `ended_at`, whatever the receiver;
    - a name one of those calls takes as an argument in a function (or in a function
      nested in it), when that function assigns it a value that mentions the column,
      assigns into it under a key that mentions the column, or calls a method on it
      (`.update`, `.append`) with an argument that mentions the column. A subscript
      assignment under that key on any other receiver is a plain dict (a response or
      CSV row) and is not a write, except on `<x>.__dict__`, which is;
    - the string literals in the arguments of `text(...)` or `exec_driver_sql(...)`,
      joined in source order (f-string parts included), that hold one of the words
      UPDATE, INSERT, or COPY and the word `ended_at`, in any letter case. Docstrings,
      log messages, and every other string are not read as SQL.

    The direction it errs in: a read of the column inside one of those arguments
    (`.values(x=Reservation.ended_at)`), or raw SQL that only filters on it beside an
    UPDATE, is reported as a write.

    Limits: it reads names, not types or values. Not seen: a column name built at run
    time (`"ended" + "_at"`, a name read from a setting); a dict or list of rows that
    reaches a writer from another function or through a second name, attribute, or
    container; SQL text assembled at run time from anything but literals; a claim
    target held in a name bound outside the function or in a parameter (read as
    live), and `ended_at=` given a name that holds None; assignment targets of `for`,
    `with ... as`, and comprehensions; a write placed inside a helper's own body. Only
    `services/reservations/app/` is scanned: not its migrations (0023's fill writes
    the column by design), its tests, the repository's scripts, or other services,
    which never write the reservations schema. The helper's own run-time check
    (RES-STATUS-4) refuses a terminal claim with no time and a live claim with one
    whatever the call looks like.
    """

    def __init__(self, module: ast.Module, rel: str) -> None:
        terminal, flowing = _scope_facts(module)
        self.stack: list[_Scope] = [_Scope("<module>", terminal, flowing, False)]
        self.exempt_defs = (
            {
                id(n)
                for n in module.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in _HELPERS
            }
            if rel == HELPER_HOME
            else set()
        )
        self.offences: list[str] = []
        self.terminal_claims: Counter[str] = Counter()

    @property
    def scope(self) -> _Scope:
        return self.stack[-1]

    def _offence(self, node: ast.AST, what: str) -> None:
        self.offences.append(f"{self.scope.name}:{node.lineno}: {what}")

    def _enter(self, fn) -> None:
        terminal, flowing = _scope_facts(fn)
        exempt = self.scope.exempt or id(fn) in self.exempt_defs
        self.stack.append(_Scope(fn.name, terminal, flowing, exempt))
        self.generic_visit(fn)
        self.stack.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter

    # --- every use of a helper's name ---

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in _HELPERS and not self.scope.exempt:
            self._offence(node, "a claim helper used other than by a direct call")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _HELPERS and not self.scope.exempt:
            self._offence(node, "a claim helper used other than by a direct call")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in _HELPERS and alias.asname not in (None, alias.name):
                self._offence(node, "a claim helper imported under another name")

    def visit_Constant(self, node: ast.Constant) -> None:
        if node.value in _HELPERS and not self.scope.exempt:
            self._offence(node, "a claim helper named in a string")

    # --- calls: claims and writes ---

    def visit_Call(self, node: ast.Call) -> None:
        if self.scope.exempt:
            self.generic_visit(node)
            return
        if _callee(node.func) in _HELPERS:
            self._claim(node)
            # The call's own function is the classified use; visit what it is reached
            # through and its arguments.
            if isinstance(node.func, ast.Attribute):
                self.visit(node.func.value)
            for child in _inputs(node):
                self.visit(child)
            return
        inputs = _value_inputs(node)
        func = node.func
        if inputs is not None:
            if any(_mentions_column(arg) for arg in inputs):
                self._offence(node, f"{_COLUMN} written outside the claim helper")
        elif _callee(func) in _RAW_SQL:
            sql = _sql_text(node)
            if _SQL_WRITE_WORD.search(sql) and _SQL_COLUMN_WORD.search(sql):
                self._offence(node, f"SQL text that may write {_COLUMN}")
        elif (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in self.scope.flowing
            and any(_mentions_column(arg) for arg in _inputs(node))
        ):
            self._offence(node, f"{_COLUMN} put into `{func.value.id}`, which is written")
        self.generic_visit(node)

    def _target(self, call: ast.Call) -> ast.AST | None:
        for kw in call.keywords:
            if kw.arg == "new_status":
                return kw.value
        index = 3 if _callee(call.func) == "_claim_status_transition" else 2
        return call.args[index] if len(call.args) > index else None

    def _claim(self, node: ast.Call) -> None:
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
            kw.arg is None for kw in node.keywords
        ):
            self._offence(node, "a claim with * or ** arguments")
            return
        target = self._target(node)
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "ReservationStatus"
        ):
            terminal = target.attr in _TERMINAL_NAMES
        elif isinstance(target, ast.Name):
            terminal = target.id in self.scope.terminal_names
        else:
            self._offence(node, "a claim whose target status cannot be classified")
            return
        given = next((kw for kw in node.keywords if kw.arg == _COLUMN), None)
        if terminal:
            if given is None or (
                isinstance(given.value, ast.Constant) and given.value.value is None
            ):
                self._offence(node, f"a terminal claim without {_COLUMN}")
            else:
                self.terminal_claims[self.scope.name] += 1
        elif given is not None:
            self._offence(node, f"a live claim that passes {_COLUMN}")

    # --- assignments ---

    def _stored(self, targets: list[ast.AST], value: ast.AST | None, node: ast.AST) -> None:
        if self.scope.exempt:
            return
        for target in targets:
            for t in _store_targets(target):
                if isinstance(t, ast.Attribute) and t.attr == _COLUMN:
                    self._offence(node, f"{_COLUMN} written outside the claim helper")
                elif isinstance(t, ast.Subscript) and _mentions_column(t.slice):
                    receiver = t.value
                    if isinstance(receiver, ast.Attribute) and receiver.attr == "__dict__":
                        self._offence(node, f"{_COLUMN} written outside the claim helper")
                    elif isinstance(receiver, ast.Name) and receiver.id in self.scope.flowing:
                        self._offence(node, f"{_COLUMN} put into `{receiver.id}`, which is written")
                elif (
                    isinstance(t, ast.Name)
                    and t.id in self.scope.flowing
                    and value is not None
                    and _mentions_column(value)
                ):
                    self._offence(node, f"{_COLUMN} put into `{t.id}`, which is written")

    def visit_Assign(self, node: ast.Assign) -> None:
        self._stored(node.targets, node.value, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._stored([node.target], node.value, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._stored([node.target], node.value, node)
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        if not self.scope.exempt and any(
            isinstance(t, ast.Attribute) and t.attr == _COLUMN for t in node.targets
        ):
            self._offence(node, f"{_COLUMN} written outside the claim helper")
        self.generic_visit(node)


def _scan(source: str, rel: str = HELPER_HOME) -> _EndedAtScan:
    module = ast.parse(source)
    scan = _EndedAtScan(module, rel)
    scan.visit(module)
    return scan


def _scan_app() -> tuple[list[str], dict[tuple[str, str], int]]:
    offences: list[str] = []
    sites: dict[tuple[str, str], int] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(APP_DIR).as_posix()
        scan = _scan(path.read_text(), rel)
        offences += [f"{rel}:{o}" for o in scan.offences]
        for fn, count in scan.terminal_claims.items():
            sites[(rel, fn)] = count
    return offences, sites


def test_every_terminal_claim_in_app_passes_a_time_and_nothing_else_writes_ended_at():
    """The seven terminal transitions (the same seven
    test_purpose_classify_marker.py enumerates), each passing a time; no live claim
    passes one; no other write of the column in any form `_EndedAtScan` names, and no
    use of a claim helper it cannot classify. A new terminal claim without a time, or
    a new site nobody added here, fails."""
    offences, sites = _scan_app()
    assert offences == []
    assert sites == {
        ("services/reservation_service.py", "_fail_create_after_its_flip"): 1,
        ("services/reservation_service.py", "apply_provision_result"): 1,
        ("services/reservation_service.py", "cancel_reservation"): 1,
        ("services/reservation_service.py", "release_reservation"): 1,
        ("tasks/expiration.py", "_complete_expired_rows"): 1,
        # The elapsed-window failure and the dynamic timeout failure.
        ("tasks/expiration.py", "_fail_timed_out_provisions"): 1,
        ("tasks/expiration.py", "_run_expiration_cycle"): 1,
    }


# Each must give exactly one offence and count no terminal claim.
_BROKEN = {
    # A claim that skips or misplaces the time.
    "terminal-without-time": """
async def f(db, rid):
    await _claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED
    )
""",
    "terminal-with-literal-none": """
async def f(db, rid):
    await _claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.CANCELLED, ended_at=None
    )
""",
    "terminal-by-keyword-without-time": """
async def f(db, rid):
    await _claim_status_transition(
        db, rid, expected=(ReservationStatus.ACTIVE,), new_status=ReservationStatus.FAILED
    )
""",
    "provision-wrapper-without-time": """
async def f(db, rid):
    await _claim_provision_transition(db, rid, ReservationStatus.FAILED)
""",
    "may-be-terminal-name-without-time": """
async def f(db, rid, ok):
    target = ReservationStatus.ACTIVE if ok else ReservationStatus.FAILED
    await _claim_provision_transition(db, rid, target)
""",
    "may-be-terminal-tuple-unpacked-name-without-time": """
async def f(db, rid, ok, now):
    target, when = (ReservationStatus.FAILED, now) if not ok else (ReservationStatus.ACTIVE, None)
    await _claim_provision_transition(db, rid, target)
""",
    "live-claim-with-time": """
async def f(db, rid, now):
    await _claim_provision_transition(db, rid, ReservationStatus.ACTIVE, ended_at=now)
""",
    "unclassifiable-target": """
async def f(db, rid, now, targets):
    await _claim_status_transition(db, rid, (ReservationStatus.ACTIVE,), targets[0], ended_at=now)
""",
    "claim-with-double-star-arguments": """
async def f(db, rid, kw):
    await _claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED, **kw
    )
""",
    # A claim the scan would not have classified before: every spelling of the helper.
    "claim-through-a-module-attribute-without-time": """
async def f(db, rid):
    await svc._claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED
    )
""",
    "provision-claim-through-a-module-attribute-without-time": """
async def f(db, rid):
    await reservation_service._claim_provision_transition(db, rid, ReservationStatus.FAILED)
""",
    "claim-helper-aliased": """
claim = _claim_status_transition

async def f(db, rid):
    await claim(db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED)
""",
    "claim-helper-imported-under-another-name": """
from app.services.reservation_service import _claim_status_transition as claim

async def f(db, rid):
    await claim(db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED)
""",
    "claim-helper-named-in-a-string": """
async def f(db, rid):
    claim = getattr(svc, "_claim_status_transition")
    await claim(db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED)
""",
    # The column written on the row object.
    "attribute-assignment": """
def f(res, now):
    res.ended_at = now
""",
    "tuple-unpacked-attribute-assignment": """
def f(res, now):
    res.status, res.ended_at = ReservationStatus.COMPLETED, now
""",
    "augmented-attribute-assignment": """
def f(res, delta):
    res.ended_at += delta
""",
    "annotated-attribute-assignment": """
def f(res, now):
    res.ended_at: datetime = now
""",
    "attribute-delete": """
def f(res):
    del res.ended_at
""",
    "instance-dict-subscript": """
def f(res, now):
    res.__dict__["ended_at"] = now
""",
    "setattr": """
def f(res, now):
    setattr(res, "ended_at", now)
""",
    "setattr-through-a-name": """
def f(res, now):
    name = "ended_at"
    setattr(res, name, now)
""",
    "set-attribute": """
def f(res, now):
    attributes.set_attribute(res, "ended_at", now)
""",
    "flag-modified": """
def f(res):
    flag_modified(res, "ended_at")
""",
    "model-keyword": """
def f(now):
    return Reservation(ended_at=now)
""",
    "model-double-star-dict": """
def f(now):
    return Reservation(**{"ended_at": now})
""",
    # The column written by a statement.
    "values-keyword": """
async def f(db, now):
    await db.execute(update(Reservation).values(ended_at=now))
""",
    "values-dict": """
async def f(db, now):
    await db.execute(update(Reservation).values({"ended_at": now}))
""",
    "values-double-star-dict": """
async def f(db, now):
    await db.execute(update(Reservation).values(**{"ended_at": now}))
""",
    "values-column-object-dict-key": """
async def f(db, rid, at):
    await db.execute(
        update(Reservation).where(Reservation.id == rid).values({Reservation.ended_at: at})
    )
""",
    "insert-values-table-column-key": """
async def f(db, x):
    await db.execute(insert(Reservation).values({Reservation.__table__.c.ended_at: x}))
""",
    "ordered-values": """
async def f(db, now):
    await db.execute(update(Reservation).ordered_values((Reservation.ended_at, now)))
""",
    "bulk-update-by-primary-key": """
async def f(db, rid, now):
    await db.execute(update(Reservation), [{"id": rid, "ended_at": now}])
""",
    "bulk-update-mappings": """
def f(session, rid, now):
    session.bulk_update_mappings(Reservation, [{"id": rid, "ended_at": now}])
""",
    "insert-from-select": """
async def f(db, rows):
    await db.execute(insert(Reservation).from_select(["id", "ended_at"], rows))
""",
    "on-conflict-do-update": """
async def f(db, rid, now):
    await db.execute(
        insert(Reservation).values(id=rid).on_conflict_do_update(
            index_elements=["id"], set_={"ended_at": now}
        )
    )
""",
    "dict-subscript-then-passed-to-values": """
async def f(db, status, now):
    values = {"status": status}
    values["ended_at"] = now
    await db.execute(update(Reservation).values(**values))
""",
    "dict-update-then-passed-to-values": """
async def f(db, now):
    v = {}
    v.update(ended_at=now)
    await db.execute(update(Reservation).values(**v))
""",
    "rows-built-then-passed-to-execute": """
async def f(db, rows):
    params = [{"id": r.id, "ended_at": r.end_time} for r in rows]
    await db.execute(update(Reservation), params)
""",
    "raw-sql-update": """
async def f(db, now):
    await db.execute(text("UPDATE reservations SET ended_at = :t"), {"t": now})
""",
    "raw-sql-lower-case": """
async def f(db, now):
    await db.execute(text("update reservations set ended_at = :t"), {"t": now})
""",
    "raw-sql-f-string": """
async def f(db, table, now):
    await db.execute(text(f"UPDATE {table} SET ended_at = :n"), {"n": now})
""",
    "raw-sql-exec-driver-sql": """
async def f(conn, rid, now):
    await conn.exec_driver_sql(
        "INSERT INTO reservations (id, ended_at) VALUES ($1, $2)", (rid, now)
    )
""",
}


@pytest.mark.parametrize("name", sorted(_BROKEN))
def test_the_guard_fails_each_way_of_skipping_or_bypassing_the_time(name):
    scan = _scan(_BROKEN[name])
    assert len(scan.offences) == 1, scan.offences
    assert scan.terminal_claims == Counter()


def test_a_function_named_like_a_helper_is_exempt_only_at_the_top_of_the_helpers_module():
    """The exemption is for the two module-level definitions in HELPER_HOME: the same
    name nested in a function, or defined in another module, is scanned, and its write
    is an offence."""
    nested = """
async def f(db, now):
    async def _claim_status_transition():
        await db.execute(update(Reservation).values(ended_at=now))
"""
    elsewhere = """
async def _claim_status_transition(db, now):
    await db.execute(update(Reservation).values(ended_at=now))
"""
    offence = f"{_COLUMN} written outside the claim helper"
    assert [o.split(": ", 1)[1] for o in _scan(nested).offences] == [offence]
    assert [o.split(": ", 1)[1] for o in _scan(elsewhere, "tasks/expiration.py").offences] == [
        offence
    ]
    assert _scan(elsewhere).offences == []


# Each must give no offence: the legitimate reads and claims the service makes today,
# in their own shapes, and the honest code an over-wide scan would refuse.
_HONEST = {
    "live-claims-without-time": """
async def f(db, rid, observed_status):
    await _claim_provision_transition(db, rid, ReservationStatus.ACTIVE)
    await _claim_provision_transition(db, rid, ReservationStatus.PENDING)
    await _claim_status_transition(db, rid, (observed_status,), observed_status)
""",
    "terminal-claim-with-time": """
async def f(db, rid, now):
    await _claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED, ended_at=now
    )
""",
    "terminal-claim-through-a-module-attribute-with-time": """
async def f(db, rid, now):
    await svc._claim_status_transition(
        db, rid, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED, ended_at=now
    )
""",
    "the-cancel-claim": """
async def cancel_reservation(db, reservation):
    cancelled_at = datetime.now(timezone.utc)
    for _ in range(3):
        leaving = reservation.status
        if await _claim_status_transition(
            db, reservation.id, (leaving,), ReservationStatus.CANCELLED, ended_at=cancelled_at
        ):
            break
""",
    "the-provision-result-claim": """
async def apply_provision_result(db, rid, succeeded):
    target = ReservationStatus.ACTIVE if succeeded else ReservationStatus.FAILED
    await _claim_provision_transition(
        db,
        rid,
        target,
        ended_at=None if succeeded else datetime.now(timezone.utc),
    )
""",
    "a-tuple-unpacked-claim-target-with-time": """
async def f(db, rid, ok, now):
    target, when = (ReservationStatus.FAILED, now) if not ok else (ReservationStatus.ACTIVE, None)
    await _claim_provision_transition(db, rid, target, ended_at=when)
""",
    "the-helpers-imported-by-name": """
from app.services.reservation_service import (
    _claim_provision_transition,
    _claim_status_transition,
)
""",
    "the-helper-itself": """
async def _claim_status_transition(db, rid, expected, new_status, *, ended_at=None):
    values = {"status": new_status}
    values["ended_at"] = ended_at
    await db.execute(update(Reservation).values(**values))


async def _claim_provision_transition(db, rid, new_status, *, ended_at=None):
    return await _claim_status_transition(
        db, rid, (ReservationStatus.PENDING_PROVISION,), new_status, ended_at=ended_at
    )
""",
    "the-helpers-error-texts": """
CLAIM_TERMINAL_NEEDS_ENDED_AT = "a transition into a terminal status needs ended_at"
CLAIM_LIVE_TAKES_NO_ENDED_AT = "only a transition into a terminal status takes ended_at"


def check(ended_at):
    if ended_at is None:
        raise ValueError(CLAIM_TERMINAL_NEEDS_ENDED_AT)
""",
    "the-model-column": """
class Reservation(Base):
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
""",
    "the-response-field": """
class ReservationResponse(BaseModel):
    ended_at: datetime | None = None
""",
    "the-report-read": """
def hours(r, window_start, window_end):
    effective_start = max(to_utc_instant(r.start_time), window_start)
    real_end = to_utc_instant(r.end_time)
    if r.ended_at is not None:
        real_end = min(real_end, to_utc_instant(r.ended_at))
    effective_end = min(real_end, window_end)
    return (effective_end - effective_start).total_seconds() / 3600.0
""",
    "a-response-built-from-the-row": """
def f(r):
    return ReservationResponse(ended_at=r.ended_at)
""",
    "a-response-dict": """
def f(r):
    out = {}
    out["ended_at"] = r.ended_at
    return out
""",
    "a-csv-row": """
def f(writer, r):
    row = {"id": str(r.id)}
    row["ended_at"] = r.ended_at.isoformat() if r.ended_at else ""
    writer.writerow(row)
""",
    "a-pydantic-copy": """
def f(resp):
    return resp.model_copy(update={"ended_at": None})
""",
    "a-sort-key": """
def f(rows):
    return sorted(rows, key=lambda r: r.ended_at or r.end_time)
""",
    "a-statement-that-filters-on-the-column": """
async def f(db, rid):
    await db.execute(select(Reservation).where(Reservation.ended_at.is_(None)))
    await db.execute(
        update(Reservation)
        .where(Reservation.id == rid, Reservation.ended_at.is_(None))
        .values(purpose="x")
    )
""",
    "a-sort-allowlist-and-a-select": """
_SORTABLE = {"ended_at": Reservation.ended_at}

async def f(db):
    return await db.execute(text("SELECT id, ended_at, updated_at FROM reservations"))
""",
    "raw-sql-that-writes-another-column": """
async def f(db, rid):
    await db.execute(text("UPDATE reservations SET purpose = 'x' WHERE id = :id"), {"id": rid})
""",
    "a-docstring-that-names-updated-at": '''
def f(r):
    """The earlier of end_time and ended_at; updated_at is never read here."""
    return r.ended_at
''',
    "a-docstring-that-names-update": '''
def f():
    """An UPDATE writes ended_at in the claim; an INSERT never does."""
''',
    "a-log-message": """
def f(logger):
    logger.info("UPDATE skipped; ended_at kept", extra={"action": "x"})
""",
}


@pytest.mark.parametrize("name", sorted(_HONEST))
def test_the_guard_passes_honest_claims_and_reads(name):
    scan = _scan(_HONEST[name])
    assert scan.offences == []


def test_the_guard_counts_each_honest_terminal_claim_once():
    def counted(name: str) -> Counter[str]:
        return _scan(_HONEST[name]).terminal_claims

    assert counted("terminal-claim-with-time") == Counter({"f": 1})
    assert counted("terminal-claim-through-a-module-attribute-with-time") == Counter({"f": 1})
    assert counted("the-cancel-claim") == Counter({"cancel_reservation": 1})
    assert counted("the-provision-result-claim") == Counter({"apply_provision_result": 1})
    assert counted("a-tuple-unpacked-claim-target-with-time") == Counter({"f": 1})
    assert counted("live-claims-without-time") == Counter()
    assert counted("the-helper-itself") == Counter()
