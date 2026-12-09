"""A reservation records its real end (issue #1938, RES-STATUS-4).

The invariant: a reservation that enters COMPLETED, CANCELLED, or FAILED has
`ended_at` set by the same conditional UPDATE that made the transition, with the
clock its caller read before the claim; a live row's `ended_at` is NULL; a lost claim
writes nothing. `_claim_status_transition` is the one writer.

This file proves it three ways:

- the helper's contract, for every target status: a terminal target needs a time
  and writes it, a live target refuses one and writes none, both refusals before any
  statement, and a lost claim keeps the winner's value;
- every one of the seven terminal sites stores its own frozen clock (a different
  instant per module, so a site that wrote another clock fails), and every
  non-terminal site leaves the column NULL;
- an AST enumeration over `app/`: every terminal claim passes a time, no live claim
  passes one, and nothing but the helper writes the column. Its fixtures attack it in
  both directions: a writer that skips the time, or writes the column another way,
  must fail it; an honest live claim, a terminal claim with a time, and a read of the
  column must pass it.

The sites run against app.database's engine (the expiration cycle opens its own
AsyncSessionLocal on it), as test_purpose_classify_marker.py does.
"""

from __future__ import annotations

import ast
import uuid
from collections import Counter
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
from sqlalchemy import event, select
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

    async def update(ids, status, *, raise_on_failure=False, succeeded=None):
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


@pytest.mark.parametrize("leaving", LIVE, ids=lambda s: s.value)
async def test_site_cancel_from_each_live_status_stores_the_request_clock(leaving):
    rid = await _insert(leaving)
    with (
        patch(f"{SVC}._fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch(f"{SVC}._archive_reservation_fork_best_effort", AsyncMock()),
        _service_clock(),
    ):
        async with TestSessionLocal() as db:
            await cancel_reservation(db, rid, USER_ID)
    assert await _row(rid) == (ReservationStatus.CANCELLED, _naive_utc(SERVICE_CLOCK))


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
        patch(f"{EXP}._update_device_statuses", AsyncMock()),
        patch(f"{EXP}._archive_reservation_fork_best_effort", AsyncMock()),
        patch(f"{EXP}._release_exclusive_devices_best_effort", AsyncMock()),
        patch(f"{EXP}._create_reservation_fork_best_effort", AsyncMock()),
    )


async def test_the_sweeps_three_terminal_sites_store_the_cycle_clock():
    """Auto-complete (RES-SWEEP-4), the elapsed-window failure (RES-SWEEP-3), and the
    dynamic timeout failure (RES-SWEEP-6) in one cycle, each storing the cycle's `now`,
    the instant the rows were selected against: at or after each row's end_time for
    the first two."""
    completed = await _insert(ReservationStatus.ACTIVE, start_offset_h=-3, end_offset_h=-1)
    elapsed = await _insert(ReservationStatus.PENDING, start_offset_h=-3, end_offset_h=-1)
    timed_out = await _insert(
        ReservationStatus.PENDING_PROVISION,
        dynamic=True,
        provision_started_at=NOW - timedelta(hours=1),
    )
    s = _sweep_seams()
    with s[0], s[1], s[2], s[3], s[4], _sweep_clock():
        await _run_expiration_cycle()
    assert await _row(completed) == (ReservationStatus.COMPLETED, _naive_utc(SWEEP_CLOCK))
    assert await _row(elapsed) == (ReservationStatus.FAILED, _naive_utc(SWEEP_CLOCK))
    assert await _row(timed_out) == (ReservationStatus.FAILED, _naive_utc(SWEEP_CLOCK))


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
_TERMINAL_NAMES = {s.value for s in TERMINAL}
_HELPERS = {"_claim_status_transition", "_claim_provision_transition"}
_COLUMN = "ended_at"


def _status_attrs(node: ast.AST) -> set[str]:
    return {
        n.attr
        for n in ast.walk(node)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and n.value.id == "ReservationStatus"
    }


class _EndedAtScan(ast.NodeVisitor):
    """Walks one module; each finding is keyed by its innermost enclosing function.

    - A call to a claim helper (outside the helpers' own bodies) is classified by its
      target: a literal `ReservationStatus.<X>`; a bare name the enclosing function
      binds to an expression naming a terminal status (apply_provision_result's
      `target = ACTIVE if succeeded else FAILED`), which may be terminal; any other
      bare name, read as live (PATCH's `observed_status`). Any other target form is an
      offence, so a new shape is looked at rather than guessed. A terminal or
      may-be-terminal claim must pass `ended_at=` with a value that is not the literal
      None, and is counted; a live claim must not pass `ended_at`.
    - Outside the helpers, writing the column is an offence: an assignment to an
      `.ended_at` attribute or to a `["ended_at"]` subscript, `ended_at=` in a call to
      `Reservation(...)` or to any `.values(...)`, the string `"ended_at"` anywhere in
      a `.values(...)` call (positional or `**` argument), `setattr(..., "ended_at",
      ...)`, and a string that holds `UPDATE` or `INSERT` (any case) and `ended_at`
      (raw SQL that may write it).

    Limits: it reads names, not types, so a claim helper reached through an alias, a
    status held in a variable bound outside the function, a write through `__dict__`,
    `update().values(**some_dict)` whose dict is built away from the call, and SQL text
    assembled from pieces none of which holds both words are not seen. The helper's own
    run-time check (RES-STATUS-4) refuses a terminal claim with no time and a live
    claim with one whatever the call looks like.
    """

    def __init__(self) -> None:
        self.stack: list[tuple[str, set[str]]] = []
        self.offences: list[str] = []
        self.terminal_claims: Counter[str] = Counter()

    def _enter(self, fn) -> None:
        terminal_names: set[str] = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and _status_attrs(node.value) & _TERMINAL_NAMES:
                terminal_names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        self.stack.append((fn.name, terminal_names))
        self.generic_visit(fn)
        self.stack.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter

    @property
    def _fn(self) -> str:
        return self.stack[-1][0] if self.stack else "<module>"

    @property
    def _in_helper(self) -> bool:
        return any(name in _HELPERS for name, _ in self.stack)

    def _offence(self, node: ast.AST, what: str) -> None:
        self.offences.append(f"{self._fn}:{node.lineno}: {what}")

    def _target(self, call: ast.Call) -> ast.AST | None:
        for kw in call.keywords:
            if kw.arg == "new_status":
                return kw.value
        index = 3 if call.func.id == "_claim_status_transition" else 2
        return call.args[index] if len(call.args) > index else None

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name) and func.id in _HELPERS and not self._in_helper:
            self._claim(node)
        elif not self._in_helper:
            is_values = isinstance(func, ast.Attribute) and func.attr == "values"
            is_model = isinstance(func, ast.Name) and func.id == "Reservation"
            if (is_values or is_model) and any(kw.arg == _COLUMN for kw in node.keywords):
                self._offence(node, f"{_COLUMN} written outside the claim helper")
            elif is_values and any(
                isinstance(n, ast.Constant) and n.value == _COLUMN
                for arg in [*node.args, *(kw.value for kw in node.keywords)]
                for n in ast.walk(arg)
            ):
                self._offence(node, f"{_COLUMN} written outside the claim helper")
            elif (
                isinstance(func, ast.Name)
                and func.id == "setattr"
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == _COLUMN
            ):
                self._offence(node, f"{_COLUMN} written outside the claim helper")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if (
            not self._in_helper
            and isinstance(node.value, str)
            and _COLUMN in node.value
            and any(word in node.value.upper() for word in ("UPDATE", "INSERT"))
        ):
            self._offence(node, f"SQL text that may write {_COLUMN}")

    def _claim(self, node: ast.Call) -> None:
        target = self._target(node)
        terminal_names = self.stack[-1][1] if self.stack else set()
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "ReservationStatus"
        ):
            terminal = target.attr in _TERMINAL_NAMES
        elif isinstance(target, ast.Name):
            terminal = target.id in terminal_names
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
                self.terminal_claims[self._fn] += 1
        elif given is not None:
            self._offence(node, f"a live claim that passes {_COLUMN}")

    def _assigned(self, targets: list[ast.AST], node: ast.AST) -> None:
        if self._in_helper:
            return
        for target in targets:
            for n in ast.walk(target):
                if isinstance(n, ast.Attribute) and n.attr == _COLUMN:
                    self._offence(node, f"{_COLUMN} written outside the claim helper")
                elif (
                    isinstance(n, ast.Subscript)
                    and isinstance(n.slice, ast.Constant)
                    and n.slice.value == _COLUMN
                ):
                    self._offence(node, f"{_COLUMN} written outside the claim helper")

    def visit_Assign(self, node: ast.Assign) -> None:
        self._assigned(node.targets, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._assigned([node.target], node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assigned([node.target], node)
        self.generic_visit(node)


def _scan(source: str) -> _EndedAtScan:
    scan = _EndedAtScan()
    scan.visit(ast.parse(source))
    return scan


def _scan_app() -> tuple[list[str], dict[tuple[str, str], int]]:
    offences: list[str] = []
    sites: dict[tuple[str, str], int] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(APP_DIR).as_posix()
        scan = _scan(path.read_text())
        offences += [f"{rel}:{o}" for o in scan.offences]
        for fn, count in scan.terminal_claims.items():
            sites[(rel, fn)] = count
    return offences, sites


def test_every_terminal_claim_in_app_passes_a_time_and_nothing_else_writes_ended_at():
    """The seven terminal transitions (the same seven
    test_purpose_classify_marker.py enumerates), each passing a time; no live claim
    passes one; no other write of the column. A new terminal claim without a time, or
    a new site nobody added here, fails."""
    offences, sites = _scan_app()
    assert offences == []
    assert sites == {
        ("services/reservation_service.py", "create_reservation"): 1,
        ("services/reservation_service.py", "apply_provision_result"): 1,
        ("services/reservation_service.py", "cancel_reservation"): 1,
        ("services/reservation_service.py", "release_reservation"): 1,
        ("tasks/expiration.py", "_complete_expired_rows"): 1,
        # The elapsed-window failure and the dynamic timeout failure.
        ("tasks/expiration.py", "_run_expiration_cycle"): 2,
    }


_BROKEN = {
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
    "live-claim-with-time": """
async def f(db, rid, now):
    await _claim_provision_transition(db, rid, ReservationStatus.ACTIVE, ended_at=now)
""",
    "unclassifiable-target": """
async def f(db, rid, now, targets):
    await _claim_status_transition(db, rid, (ReservationStatus.ACTIVE,), targets[0], ended_at=now)
""",
    "attribute-assignment": """
def f(res, now):
    res.ended_at = now
""",
    "values-keyword": """
async def f(db, now):
    await db.execute(update(Reservation).values(ended_at=now))
""",
    "values-dict": """
async def f(db, now):
    await db.execute(update(Reservation).values({"ended_at": now}))
""",
    "model-keyword": """
def f(now):
    return Reservation(ended_at=now)
""",
    "subscript-assignment": """
def f(values, now):
    values["ended_at"] = now
""",
    "setattr": """
def f(res, now):
    setattr(res, "ended_at", now)
""",
    "values-double-star-dict": """
async def f(db, now):
    await db.execute(update(Reservation).values(**{"ended_at": now}))
""",
    "raw-sql-update": """
async def f(db, now):
    await db.execute(text("UPDATE reservations SET ended_at = :t"), {"t": now})
""",
}


@pytest.mark.parametrize("name", sorted(_BROKEN))
def test_the_guard_fails_each_way_of_skipping_or_bypassing_the_time(name):
    scan = _scan(_BROKEN[name])
    assert len(scan.offences) == 1, scan.offences
    assert scan.terminal_claims == Counter()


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
    "may-be-terminal-name-with-time": """
async def f(db, rid, ok, now):
    target = ReservationStatus.ACTIVE if ok else ReservationStatus.FAILED
    await _claim_provision_transition(db, rid, target, ended_at=None if ok else now)
""",
    "reads-of-the-column": """
def f(r, end):
    real_end = min(end, r.ended_at) if r.ended_at is not None else end
    return ReservationResponse(ended_at=r.ended_at), real_end
""",
    "a-sort-allowlist-and-a-select": """
_SORTABLE = {"ended_at": Reservation.ended_at}

async def f(db):
    return await db.execute(text("SELECT id, ended_at FROM reservations"))
""",
    "the-helper-itself": """
async def _claim_status_transition(db, rid, expected, new_status, *, ended_at=None):
    values = {"status": new_status}
    values["ended_at"] = ended_at
    await db.execute(update(Reservation).values(**values))
""",
}


@pytest.mark.parametrize("name", sorted(_HONEST))
def test_the_guard_passes_honest_claims_and_reads(name):
    scan = _scan(_HONEST[name])
    assert scan.offences == []


def test_the_guard_counts_each_honest_terminal_claim_once():
    assert _scan(_HONEST["terminal-claim-with-time"]).terminal_claims == Counter({"f": 1})
    assert _scan(_HONEST["may-be-terminal-name-with-time"]).terminal_claims == Counter({"f": 1})
    assert _scan(_HONEST["live-claims-without-time"]).terminal_claims == Counter()
