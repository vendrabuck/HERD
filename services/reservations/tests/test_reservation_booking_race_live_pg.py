"""Postgres-live proof that no two holding reservations of an exclusive device overlap,
whichever booking writers race (issue #1952, RES-CONFLICT-4).

Three writers create or widen a reservation's hold on a device: a create, a PATCH that
adds a device, and a PATCH that extends the end time. Each judges its window with one
conflict read and then writes, at READ COMMITTED, so between the read and the commit a
concurrent writer's uncommitted row is invisible to it. Before #1952 the create and the
PATCH-add serialized on per-device advisory locks, but the extension took none, so an
extension and a create (or an add) of the same device over the extended span could both
commit; and two edits of one reservation (one adding a device, one extending) each
judged only its own half of the final hold.

Every case here drives the real service functions over SEPARATE Postgres sessions with
the interleaving FORCED, not left to timing: the first writer is held at a named point
(right after a PATCH's first read of its row, before any lock; inside
`_assert_no_window_conflicts` after its conflict read passed, its device locks held; or
at its outbox write, its row locked, before its commit) until each later writer has
either finished or is seen waiting on a lock in `pg_stat_activity` (under its own
application name). Then the first is released. Cases:

  - extension against create, extension against device add, and extension against the
    extension of a neighbouring booking of the same device, each in both orders, plus
    create against create, create against add (both orders), and add against add, so the
    older locks are proven live too: the held writer wins, the second waited on the
    device lock and is refused with the 409 sentence of its own path (the neighbours'
    extensions both stand, since neither reaches the other's committed start);
  - a device add and an extension of ONE reservation, in both orders, the first held
    either inside its conflict check (before it re-reads its row) or at its outbox
    write (after its status guard locked the row, before its commit): exactly one is
    kept and the other is refused as changed by another edit, nothing of it written;
  - an edit that extends AND adds, held after both its checks, against a create of the
    added device or of the extended one: the create waits on the lock of the device it
    names, so the PATCH locked both claims' devices;
  - edits judged against a stale read (RES-PATCH-15): a shortening (alone, or with a
    removal) read before another edit shortened the row further and a create booked the
    freed span, which must not lengthen the committed row; a purpose-only edit read the
    same way, which is kept and leaves the end alone; an extension read before a
    shortening and a create in the freed span; two removals of one device. The stale
    edit is refused as changed by another edit;
  - many-task random runs of creates, adds, extensions, and combined add-and-extend
    edits over a few devices, each writer pausing a random moment between its conflict
    read and its commit, with no deadlock and no other error.

The provision result of a dynamic booking is a booking writer too (issue #1964): it
attaches the booking's instance devices through the same gate, and every other writer
judges an instance device held by the booking that requested it from the moment
inventory answers it with that request's id. Cases: a create of the instance device
before the result (refused on the requester's window), a create that waits on the
result's device lock while the result is held before its commit (refused once the
result commits), a booking committed before the rule shipped (the result fails the
dynamic booking instead of attaching), and seeded runs of creates racing the result
with random pauses.

After every case a direct read of the ledger (a self-join of `reservation_devices` and
`reservations`) finds no two holding rows of any of the test's devices that overlap.
The one exception is by decision (issue #1965, RES-CONFLICT-10): a writer that read a
device shared before an admin made it exclusive can still commit over another
writer's window; that case asserts the pair is reported, naming both rows.

Gate-ledger scoping follows test_reservation_patch_race_live_pg.py (issue #819): random
owners and device ids, bystander rows of the same devices seeded and asserted untouched,
every other reservation snapshotted before and after, own rows and outbox events deleted
in a finally. Rows start 30 hours ahead so a live sweeper never activates them.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from app.services.reservation_service import (
    ReservationChangedDuringEdit,
    ReservationStatusChanged,
    WindowConflict,
    create_reservation,
    update_reservation,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}


def _make_engine(application_name: str | None = None):
    settings = dict(_CONNECT_ARGS["server_settings"])
    if application_name:
        settings["application_name"] = application_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
UTC = timezone.utc
H = timedelta(hours=1)
WAIT_SECONDS = 10.0
LIVE = (ReservationStatus.PENDING, ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE)

CREATE_REFUSAL = "Time conflict: devices ['{d}'] already reserved in the requested window"
EXTEND_REFUSAL = "Time conflict: devices ['{d}'] already reserved in the extended window"
EDITED_REFUSAL = "Reservation was changed by another edit during the update; nothing was changed"


@pytest.fixture
async def pg_engine():
    engine = _make_engine()
    await assert_connected_schema(engine, "reservations")
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(pg_engine):
    # expire_on_commit=False mirrors herd_common.database.make_database.
    return async_sessionmaker(pg_engine, expire_on_commit=False)


class Scope:
    """Random owners and devices of one test; a bystander owner whose rows share the
    devices and must come through every case untouched."""

    def __init__(self, session_factory):
        self.sessions = session_factory
        self.owners = [uuid.uuid4() for _ in range(6)]
        self.bystander = uuid.uuid4()
        self.devices = [uuid.uuid4() for _ in range(3)]
        self.base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + 30 * H

    @property
    def everyone(self):
        return [*self.owners, self.bystander]

    async def insert(
        self, owner, devices, start, end, status=ReservationStatus.PENDING, request=None
    ):
        rid = uuid.uuid4()
        async with self.sessions() as s:
            row = Reservation(
                id=rid,
                user_id=owner,
                device_ids=[str(d) for d in devices],
                topology_type=TopologyType.PHYSICAL,
                purpose="live booking race",
                start_time=start,
                end_time=end,
                status=status,
            )
            if request is not None:
                row.dynamic_requests = [
                    ReservationDynamicRequest(id=request, template_id=uuid.uuid4())
                ]
            s.add(row)
            await s.commit()
        return rid

    async def seed_bystanders(self):
        """Rows of the bystander on the test's devices, far outside every window the
        cases book, and a CANCELLED one across them, which holds nothing."""
        b = self.base
        for i, device in enumerate(self.devices):
            await self.insert(self.bystander, [device], b + (60 + i) * H, b + (61 + i) * H)
        await self.insert(
            self.bystander, self.devices, b, b + 50 * H, status=ReservationStatus.CANCELLED
        )

    async def snapshot(self, owners, *, exclude: bool):
        cond = Reservation.user_id.notin_(owners) if exclude else Reservation.user_id.in_(owners)
        async with self.sessions() as s:
            rows = (
                await s.execute(
                    select(
                        Reservation.id,
                        Reservation.status,
                        Reservation.start_time,
                        Reservation.end_time,
                    ).where(cond)
                )
            ).all()
            members = (
                await s.execute(
                    select(ReservationDevice.reservation_id, ReservationDevice.device_id).where(
                        ReservationDevice.reservation_id.in_([r.id for r in rows])
                    )
                )
            ).all()
        devices: dict[uuid.UUID, set] = {}
        for m in members:
            devices.setdefault(m.reservation_id, set()).add(m.device_id)
        return {
            r.id: (r.status, r.start_time, r.end_time, frozenset(devices.get(r.id, ())))
            for r in rows
        }

    async def my_ids(self):
        async with self.sessions() as s:
            return list(
                (
                    await s.execute(
                        select(Reservation.id).where(Reservation.user_id.in_(self.everyone))
                    )
                )
                .scalars()
                .all()
            )

    async def wipe_owned(self):
        """Delete the owners' rows (not the bystander's) between runs of one test."""
        async with self.sessions() as s:
            ids = (
                (
                    await s.execute(
                        select(Reservation.id).where(Reservation.user_id.in_(self.owners))
                    )
                )
                .scalars()
                .all()
            )
            await _delete(s, list(ids))
            await s.commit()

    async def overlapping_pairs(self) -> list:
        """Every pair of holding rows sharing one of the test's devices over overlapping
        time, judged by Postgres on the committed ledger."""
        a, b = aliased(Reservation), aliased(Reservation)
        da, db_ = aliased(ReservationDevice), aliased(ReservationDevice)
        stmt = (
            select(da.device_id, a.id, b.id)
            .join(da, da.reservation_id == a.id)
            .join(db_, and_(db_.device_id == da.device_id, db_.reservation_id != a.id))
            .join(b, b.id == db_.reservation_id)
            .where(
                da.device_id.in_(self.devices),
                a.status.in_(LIVE),
                b.status.in_(LIVE),
                a.start_time < b.end_time,
                b.start_time < a.end_time,
            )
        )
        async with self.sessions() as s:
            return list((await s.execute(stmt)).all())

    async def row(self, rid):
        async with self.sessions() as s:
            r = (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
            return r.end_time, {uuid.UUID(str(d)) for d in r.device_ids}


async def _delete(s, ids):
    if not ids:
        return
    await s.execute(
        text("DELETE FROM reservation_devices WHERE reservation_id = ANY(:ids)"), {"ids": ids}
    )
    await s.execute(
        text("DELETE FROM reservation_dynamic_requests WHERE reservation_id = ANY(:ids)"),
        {"ids": ids},
    )
    await s.execute(
        text("DELETE FROM outbox WHERE payload->>'reservation_id' = ANY(:ids)"),
        {"ids": [str(i) for i in ids]},
    )
    await s.execute(text("DELETE FROM reservations WHERE id = ANY(:ids)"), {"ids": ids})


@pytest.fixture
async def scope(session_factory):
    sc = Scope(session_factory)
    foreign_before = await sc.snapshot(sc.everyone, exclude=True)
    await sc.seed_bystanders()
    bystanders_before = await sc.snapshot([sc.bystander], exclude=False)
    try:
        yield sc
        assert await sc.snapshot([sc.bystander], exclude=False) == bystanders_before
        assert await sc.snapshot(sc.everyone, exclude=True) == foreign_before
    finally:
        mine = await sc.my_ids()
        async with session_factory() as s:
            await _delete(s, mine)
            await s.commit()


def _inventory(ids, token):
    async def answer():
        return [
            {
                "id": str(d),
                "name": f"live-{str(d)[:6]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": True,
            }
            for d in ids
        ]

    return answer()


class Gate:
    """Where the held writer stops: "read", right after a PATCH's first read of its
    row, before any lock; "check", inside its `nth` conflict check once that read
    passed, its device locks held; "commit", at its outbox write, after its status
    guard locked the row and before its commit (a PATCH only)."""

    def __init__(self, where="check", nth=1):
        self.where = where
        self.nth = nth
        self.seen = 0
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def hold(self, where):
        if where != self.where:
            return
        self.seen += 1
        if self.seen == self.nth:
            self.reached.set()
            await asyncio.wait_for(self.release.wait(), WAIT_SECONDS)


# The writer held at its gate, set inside the held writer's own task only.
_HELD: contextvars.ContextVar[Gate | None] = contextvars.ContextVar("held", default=None)
# A pause after a PATCH's first read and again between a writer's conflict read and its
# commit, for the random runs.
_PAUSE: contextvars.ContextVar[float] = contextvars.ContextVar("pause", default=0.0)
# A pause at the outbox write, before the commit, for the provision-result runs.
_COMMIT_PAUSE: contextvars.ContextVar[float] = contextvars.ContextVar("commit_pause", default=0.0)


def _gated(real):
    """`_assert_no_window_conflicts` that, once the real check passed, holds the writer
    whose task set _HELD until released, and pauses any writer for its _PAUSE: the
    point after the conflict read and before the commit, on every booking path."""

    async def check(*args, **kwargs):
        await real(*args, **kwargs)
        gate = _HELD.get()
        if gate is not None:
            await gate.hold("check")
        pause = _PAUSE.get()
        if pause:
            await asyncio.sleep(pause)

    return check


def _gated_outbox(real):
    """The outbox write that holds the writer whose gate is set to "commit"."""

    async def enqueue(*args, **kwargs):
        gate = _HELD.get()
        if gate is not None:
            await gate.hold("commit")
        pause = _COMMIT_PAUSE.get()
        if pause:
            await asyncio.sleep(pause)
        return await real(*args, **kwargs)

    return enqueue


def _gated_read(real):
    """The PATCH's first read of its row that holds the writer whose gate is set to
    "read", and pauses any writer for its _PAUSE: the edit has read the row and taken
    no lock."""

    async def read(*args, **kwargs):
        found = await real(*args, **kwargs)
        gate = _HELD.get()
        if gate is not None:
            await gate.hold("read")
        pause = _PAUSE.get()
        if pause:
            await asyncio.sleep(pause)
        return found

    return read


@contextlib.contextmanager
def _patched():
    with (
        patch(f"{SVC}._fetch_devices", new=_inventory),
        patch(f"{SVC}._assert_no_window_conflicts", new=_gated(svc._assert_no_window_conflicts)),
        patch(f"{SVC}.enqueue_event", new=_gated_outbox(svc.enqueue_event)),
        patch(f"{SVC}.get_reservation", new=_gated_read(svc.get_reservation)),
        # Every row is PENDING, so no path writes inventory; a call would be a defect.
        patch(f"{SVC}._update_device_statuses", new=AsyncMock(side_effect=AssertionError)),
    ):
        yield


# The three writers, each in its own session; a refusal is returned, not raised.


async def _run(sessions, call):
    async with sessions() as s:
        try:
            return await call(s)
        except LookupError as exc:
            return exc


def create(sc, owner, devices, start, end):
    body = ReservationCreate(device_ids=list(devices), start_time=start, end_time=end)
    return lambda s: create_reservation(s, body, sc.owners[owner], "t")


def edit(sc, owner, rid, *, end=None, devices=None, purpose=None):
    body = ReservationUpdate(
        end_time=end, device_ids=None if devices is None else list(devices), purpose=purpose
    )
    return lambda s: update_reservation(s, rid, sc.owners[owner], body, token="t")


async def _second_is_waiting(sessions, app_name) -> bool:
    async with sessions() as s:
        n = (
            await s.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a "
                    "AND wait_event_type = 'Lock'"
                ),
                {"a": app_name},
            )
        ).scalar_one()
    return n > 0


async def _staged_many(sc, first, others, gate):
    """Run `first` until it reaches its hold point (`gate`), then each of `others` in
    turn, each in its own session, until it has either finished or is waiting on a
    lock; then release `first`. Returns the outcome of `first`, the outcomes of
    `others`, and for each of `others` whether it was seen waiting."""
    engines = []
    first_task = asyncio.create_task(_held_run(sc, first, gate))
    tasks: list[asyncio.Task] = []
    waited: list[bool] = []
    try:
        await asyncio.wait_for(gate.reached.wait(), WAIT_SECONDS)
        for call in others:
            tag = f"booking-race-second-{uuid.uuid4().hex}"
            engine = _make_engine(application_name=tag)
            engines.append(engine)
            task = asyncio.create_task(
                _run(async_sessionmaker(engine, expire_on_commit=False), call)
            )
            tasks.append(task)
            deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
            seen_waiting = False
            while not task.done():
                if await _second_is_waiting(sc.sessions, tag):
                    seen_waiting = True
                    break
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail("a second writer neither finished nor waited on a lock")
                await asyncio.sleep(0.02)
            waited.append(seen_waiting)
        gate.release.set()
        one = await asyncio.wait_for(first_task, WAIT_SECONDS)
        rest = [await asyncio.wait_for(t, WAIT_SECONDS) for t in tasks]
    finally:
        gate.release.set()
        for t in (first_task, *tasks):
            if not t.done():
                t.cancel()
        for engine in engines:
            await engine.dispose()
    return one, rest, waited


async def _held_run(sc, call, gate):
    _HELD.set(gate)
    return await _run(sc.sessions, call)


async def _staged(sc, first, second, where="check"):
    """Run `first` until it reaches its hold point (`Gate`), then `second`, until it has
    either finished or is waiting on a lock; then release `first`. Returns the two
    outcomes and whether `second` was seen waiting."""
    one, [two], [waited] = await _staged_many(sc, first, [second], Gate(where))
    return one, two, waited


# The staged pairs. A holds D over [b, b + 2h) and extends to b + 4h; a create, or an
# add to C (which holds E over [b + 3h, b + 5h)), books D over [b + 3h, b + 5h), which
# meets only A's new span. N holds D over [b + 4h, b + 6h) and extends to b + 8h, so
# it and A's extension never meet. Expected: the held writer is kept, the second waits
# on D's lock and is then refused with its own path's sentence (both kept for the
# neighbours).

PAIRS = {
    "extend-then-create": ("extend_a", "create_b"),
    "create-then-extend": ("create_b", "extend_a"),
    "extend-then-add": ("extend_a", "add_to_c"),
    "add-then-extend": ("add_to_c", "extend_a"),
    "extend-then-extend-neighbour": ("extend_a", "extend_n"),
    "extend-neighbour-then-extend": ("extend_n", "extend_a"),
    "create-then-create": ("create_b", "create_b2"),
    "create-then-add": ("create_b", "add_to_c"),
    "add-then-create": ("add_to_c", "create_b"),
    "add-then-add": ("add_to_c", "add_to_c2"),
}


@pytest.mark.parametrize("case", list(PAIRS))
async def test_two_booking_writers_of_one_device_never_both_hold_it(scope, case):
    sc, b = scope, scope.base
    d, e, f = sc.devices
    first, second = PAIRS[case]
    a = await sc.insert(sc.owners[0], [d], b, b + 2 * H)
    c = await sc.insert(sc.owners[2], [e], b + 3 * H, b + 5 * H)
    c2 = await sc.insert(sc.owners[4], [f], b + 4 * H, b + 5 * H)
    # N, only in its own cases (it would refuse the others' bookings of D outright),
    # starts where A's extension ends; its own extension moves only its end.
    n = None
    if "extend_n" in (first, second):
        n = await sc.insert(sc.owners[3], [d], b + 4 * H, b + 6 * H)
    writers = {
        "extend_a": (edit(sc, 0, a, end=b + 4 * H), EXTEND_REFUSAL),
        "extend_n": (edit(sc, 3, n, end=b + 8 * H), EXTEND_REFUSAL),
        "create_b": (create(sc, 1, [d], b + 3 * H, b + 5 * H), CREATE_REFUSAL),
        "create_b2": (create(sc, 5, [d], b + 4 * H, b + 6 * H), CREATE_REFUSAL),
        "add_to_c": (edit(sc, 2, c, devices=[e, d]), CREATE_REFUSAL),
        "add_to_c2": (edit(sc, 4, c2, devices=[f, d]), CREATE_REFUSAL),
    }
    with _patched():
        one, two, waited = await _staged(sc, writers[first][0], writers[second][0])

    assert await sc.overlapping_pairs() == []
    assert isinstance(one, Reservation), one
    if {first, second} == {"extend_a", "extend_n"}:
        assert isinstance(two, Reservation), two
    else:
        assert isinstance(two, WindowConflict), two
        assert two.detail == writers[second][1].format(d=d)
        assert [h.device_id for h in two.conflicts] == [d]
    # The second writer reached D's lock while the first held it.
    assert waited is True


SAME_ROW = {
    "add-then-extend": ("add", "extend"),
    "extend-then-add": ("extend", "add"),
}


@pytest.mark.parametrize("where", ["check", "commit"])
@pytest.mark.parametrize("case", list(SAME_ROW))
async def test_an_add_and_an_extension_of_one_reservation_never_both_stand(scope, case, where):
    """A holds D over [b, b + 2h); X holds E over [b + 2h, b + 4h). Adding E to A judges
    [b, b + 2h) and finds it free; extending A to b + 4h judges D over [b + 2h, b + 4h)
    and finds it free. Both kept would hold E over [b, b + 4h), across X. Exactly one is
    kept; the other is refused as changed by another edit and writes nothing.

    Held in its conflict check, the first edit has not re-read its row yet: the second
    commits and the first's re-read refuses. Held after its status guard, the first
    holds the row lock: the second's re-read waits on it, then refuses."""
    sc, b = scope, scope.base
    d, e, _ = sc.devices
    a = await sc.insert(sc.owners[0], [d], b, b + 2 * H)
    x = await sc.insert(sc.owners[1], [e], b + 2 * H, b + 4 * H)
    writers = {
        "add": edit(sc, 0, a, devices=[d, e]),
        "extend": edit(sc, 0, a, end=b + 4 * H),
    }
    first, second = SAME_ROW[case]
    with _patched():
        one, two, waited = await _staged(sc, writers[first], writers[second], where)

    assert await sc.overlapping_pairs() == []
    kept = {"add": (b + 2 * H, {d, e}), "extend": (b + 4 * H, {d})}
    outcomes = {first: one, second: two}
    winners = [k for k, r in outcomes.items() if isinstance(r, Reservation)]
    assert len(winners) == 1, outcomes
    assert winners == [first if where == "commit" else second]
    assert waited is (where == "commit")
    [loser] = [k for k in outcomes if k not in winners]
    refused = outcomes[loser]
    assert isinstance(refused, svc.ReservationChangedDuringEdit), refused
    assert str(refused) == EDITED_REFUSAL
    assert await sc.row(a) == kept[winners[0]]
    assert (await sc.row(x)) == (b + 4 * H, {e})


# One PATCH that extends AND adds, against a create of the added device or of the
# extended one. The PATCH locks both claims' devices in its one pass and is held after
# its second check, both claims judged; the create must wait on the device it names.


@pytest.mark.parametrize("booked", ["added-device", "extended-device"])
async def test_an_extend_and_add_edit_holds_both_claims_devices_against_a_create(scope, booked):
    """A holds D over [b, b + 2h) and is PATCHed to end at b + 4h holding D and F. A
    create of F over [b + 1h, b + 3h) meets the added device's claim, one of D over
    [b + 3h, b + 5h) only the extension's: either way the create waits on the lock of
    the device it names and is refused once the PATCH commits."""
    sc, b = scope, scope.base
    d, _, f = sc.devices
    a = await sc.insert(sc.owners[0], [d], b, b + 2 * H)
    patch_a = edit(sc, 0, a, end=b + 4 * H, devices=[d, f])
    if booked == "added-device":
        target, window = f, (b + H, b + 3 * H)
    else:
        target, window = d, (b + 3 * H, b + 5 * H)
    with _patched():
        one, [two], [waited] = await _staged_many(
            sc, patch_a, [create(sc, 1, [target], *window)], Gate("check", nth=2)
        )

    assert await sc.overlapping_pairs() == []
    assert isinstance(one, Reservation), one
    assert isinstance(two, WindowConflict), two
    assert two.detail == CREATE_REFUSAL.format(d=target)
    assert waited is True
    assert await sc.row(a) == (b + 4 * H, {d, f})


# Edits that narrow, judged against a stale read. A holds D (and E) over [b, b + 4h).
# Y reads A and is held before any lock; X shortens A to b + 2h and commits; Z books D
# over [b + 3h, b + 5h), legal once X committed. Y then writes an end of b + 3.5h:
# shorter than the end Y read, longer than the committed one, over Z.

STALE = {
    "shorten": ({"end": 3.5}, ReservationChangedDuringEdit),
    "shorten-and-remove": ({"end": 3.5, "devices": "d"}, ReservationChangedDuringEdit),
    # A purpose-only edit writes neither the end nor the devices: it is kept and the
    # committed end stays X's.
    "purpose-only": ({"purpose": "renamed"}, Reservation),
}


@pytest.mark.parametrize("case", list(STALE))
async def test_an_edit_judged_against_a_stale_read_never_lengthens_the_committed_row(scope, case):
    sc, b = scope, scope.base
    d, e, _ = sc.devices
    spec, expected = STALE[case]
    devices = [d, e] if spec.get("devices") else [d]
    a = await sc.insert(sc.owners[0], devices, b, b + 4 * H)
    y = edit(
        sc,
        0,
        a,
        end=b + spec["end"] * H if "end" in spec else None,
        devices=[d] if spec.get("devices") else None,
        purpose=spec.get("purpose"),
    )
    x = edit(sc, 0, a, end=b + 2 * H)
    z = create(sc, 1, [d], b + 3 * H, b + 5 * H)
    with _patched():
        one, (x_result, z_result), waited = await _staged_many(sc, y, [x, z], Gate("read"))

    assert await sc.overlapping_pairs() == []
    assert isinstance(x_result, Reservation), x_result
    assert isinstance(z_result, Reservation), z_result
    assert waited == [False, False]
    assert isinstance(one, expected), one
    if expected is ReservationChangedDuringEdit:
        assert str(one) == EDITED_REFUSAL
    # The row is exactly what X left, whatever Y asked for.
    assert await sc.row(a) == (b + 2 * H, set(devices))
    async with sc.sessions() as s:
        purpose = (
            await s.execute(select(Reservation.purpose).where(Reservation.id == a))
        ).scalar_one()
    assert purpose == ("renamed" if case == "purpose-only" else "live booking race")


@pytest.mark.parametrize("where", ["read", "check"])
async def test_an_extension_read_before_a_shortening_committed_is_refused(scope, where):
    """A holds D over [b, b + 4h). Y extends A to b + 6h and judges [b + 4h, b + 6h),
    the span past the end it read. X shortens A to b + 2h and commits; Z books D over
    [b + 2h, b + 3h), in the span X freed. Y's claim never covered that span, so Y may
    not stand on the shortened row: it is refused as changed by another edit and Z is
    kept.

    Held at its read, Y holds nothing and Z commits before Y locks; held in its check,
    Y holds D's lock, so Z waits on it and commits after Y's refusal."""
    sc, b = scope, scope.base
    d, _, _ = sc.devices
    a = await sc.insert(sc.owners[0], [d], b, b + 4 * H)
    y = edit(sc, 0, a, end=b + 6 * H)
    x = edit(sc, 0, a, end=b + 2 * H)
    z = create(sc, 1, [d], b + 2 * H, b + 3 * H)
    with _patched():
        one, (x_result, z_result), waited = await _staged_many(sc, y, [x, z], Gate(where))

    assert await sc.overlapping_pairs() == []
    assert isinstance(x_result, Reservation), x_result
    assert isinstance(one, ReservationChangedDuringEdit), one
    assert str(one) == EDITED_REFUSAL
    assert isinstance(z_result, Reservation), z_result
    assert waited == [False, where == "check"]
    assert await sc.row(a) == (b + 2 * H, {d})


@pytest.mark.parametrize("where", ["read", "commit"])
async def test_two_removals_of_one_device_from_one_reservation(scope, where):
    """A holds D and E; two PATCHes each remove E. Held at its read, the first finds at
    its re-read that the second removed E already; held at its outbox write, it holds
    the row lock and the second waits on it at its re-read, then finds E gone. Either
    way the later one is refused as changed by another edit, cleanly: no membership
    row is deleted twice (an ORM delete that matches no row would warn, and every
    warning fails this suite)."""
    sc, b = scope, scope.base
    d, e, _ = sc.devices
    a = await sc.insert(sc.owners[0], [d, e], b, b + 2 * H)
    first = edit(sc, 0, a, devices=[d])
    second = edit(sc, 0, a, devices=[d])
    with _patched():
        one, two, waited = await _staged(sc, first, second, where)

    loser, winner = (one, two) if where == "read" else (two, one)
    assert isinstance(winner, Reservation), winner
    assert isinstance(loser, ReservationChangedDuringEdit), loser
    assert str(loser) == EDITED_REFUSAL
    assert waited is (where == "commit")
    assert await sc.row(a) == (b + 2 * H, {d})


async def test_random_booking_writers_never_overlap(scope):
    """Seeded runs of eight writers started together over three devices, each pausing
    up to 40 ms after a PATCH's first read of its row and again between its conflict
    read and its commit: creates, extensions, adds, combined add and extend edits,
    shortenings, and removals, so edits judged against a stale read race the rest."""
    sc = scope
    d_all = sc.devices
    kinds_seen: dict[str, int] = {}
    for seed in range(12):
        rng = random.Random(1952 + seed)
        await sc.wipe_owned()
        b = sc.base
        rows = []
        for i in range(4):
            start = b + rng.randint(0, 10) * H
            devs = rng.sample(d_all, rng.randint(1, 2))
            end = start + rng.randint(1, 3) * H
            # The ledger starts out holding the invariant: a draw that would overlap a
            # row already seeded is not seeded.
            if any(set(devs) & set(o[2]) and start < o[3] and o[4] < end for o in rows):
                continue
            rid = await sc.insert(sc.owners[i], devs, start, end)
            rows.append((i, rid, devs, end, start))
        assert await sc.overlapping_pairs() == []
        calls = []
        for _ in range(8):
            kind = rng.choice(["create", "extend", "add", "add_extend", "shorten", "remove"])
            if kind in ("shorten", "remove"):
                owner, rid, devs, end, start = rng.choice(rows)
                if kind == "shorten" and end - start > H:
                    call = edit(sc, owner, rid, end=end - H)
                elif kind == "remove" and len(devs) > 1:
                    call = edit(sc, owner, rid, devices=devs[:1])
                else:
                    kind, call = "extend", edit(sc, owner, rid, end=end + H)
            elif kind == "create":
                start = b + rng.randint(0, 12) * H
                devs = rng.sample(d_all, rng.randint(1, 2))
                call = create(sc, 5, devs, start, start + rng.randint(1, 4) * H)
            else:
                owner, rid, devs, end, _start = rng.choice(rows)
                new_end = end + rng.randint(1, 4) * H if kind != "add" else None
                extra = [d for d in d_all if d not in devs]
                new_devs = [*devs, rng.choice(extra)] if kind != "extend" and extra else None
                call = edit(sc, owner, rid, end=new_end, devices=new_devs)
            calls.append((kind, call, rng.uniform(0, 0.04)))
        start_line = asyncio.Event()

        async def go(call, pause):
            _PAUSE.set(pause)
            await start_line.wait()
            return await _run(sc.sessions, call)

        with _patched():
            tasks = [asyncio.create_task(go(call, pause)) for _, call, pause in calls]
            start_line.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 6 * WAIT_SECONDS)

        for (kind, _, _), result in zip(calls, results, strict=True):
            assert isinstance(
                result, (Reservation, WindowConflict, ReservationStatusChanged, LookupError)
            ), (seed, kind, result)
            outcome = "kept" if isinstance(result, Reservation) else "refused"
            kinds_seen[f"{kind}:{outcome}"] = kinds_seen.get(f"{kind}:{outcome}", 0) + 1
        assert await sc.overlapping_pairs() == [], (seed, calls, results)
    # Not vacuous: a create, an add, and an extension were each kept and refused, and
    # a shortening and a removal were each kept.
    for kind in ("create", "extend", "add"):
        assert kinds_seen.get(f"{kind}:kept"), kinds_seen
        assert kinds_seen.get(f"{kind}:refused"), kinds_seen
    for kind in ("shorten", "remove"):
        assert kinds_seen.get(f"{kind}:kept"), kinds_seen


# --- the provision result is a booking writer (issue #1964) -------------------------
#
# A, a dynamic booking of the bystander-free owner 0, holds a physical device E over
# [b, b + 5h) in PENDING_PROVISION with one dynamic request R. Execution has created X
# (the test's device D) for R, and inventory answers X with request_id R. Its provision
# result reports X.


def _instance_inventory(x, request):
    """`_fetch_devices` answering X with its request id, any other device plain."""

    async def fetch(ids, token):
        return [
            {
                "id": str(d),
                "name": f"live-{str(d)[:6]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": True,
                **({"request_id": str(request)} if d == x else {}),
            }
            for d in ids
        ]

    return fetch


async def _system_read(ids):
    return [{"id": str(d), "exclusive": True} for d in ids]


@contextlib.contextmanager
def _result_patched(x, request):
    with (
        _patched(),
        patch(f"{SVC}._fetch_devices", new=_instance_inventory(x, request)),
        patch(f"{SVC}._fetch_devices_best_effort", new=_system_read),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{SVC}._release_exclusive_devices_best_effort", new=AsyncMock()),
    ):
        yield


def result(rid, devices):
    async def call(s):
        row, applied = await svc.apply_provision_result(
            s, rid, succeeded=True, device_ids=list(devices)
        )
        return row

    return call


async def _dynamic_booking(sc):
    b = sc.base
    x, e, _ = sc.devices
    request = uuid.uuid4()
    a = await sc.insert(
        sc.owners[0],
        [e],
        b,
        b + 5 * H,
        status=ReservationStatus.PENDING_PROVISION,
        request=request,
    )
    return a, x, request


async def _status_and_devices(sc, rid):
    async with sc.sessions() as s:
        r = (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
        return r.status, {uuid.UUID(str(d)) for d in r.device_ids}


async def test_a_create_of_an_instance_device_before_its_result_is_refused(scope):
    """The create runs once X exists and before the result: X is held by A over A's
    window, so the create is refused; the result then attaches X."""
    sc, b = scope, scope.base
    a, x, request = await _dynamic_booking(sc)
    _, e, _ = sc.devices
    with _result_patched(x, request):
        refused = await _run(sc.sessions, create(sc, 1, [x], b + 2 * H, b + 3 * H))
        activated = await _run(sc.sessions, result(a, [x]))

    assert isinstance(refused, WindowConflict), refused
    assert refused.detail == CREATE_REFUSAL.format(d=x)
    assert [h.device_id for h in refused.conflicts] == [x]
    assert activated.status == ReservationStatus.ACTIVE
    assert await _status_and_devices(sc, a) == (ReservationStatus.ACTIVE, {e, x})
    assert await sc.overlapping_pairs() == []


async def test_a_create_waits_on_the_results_device_lock_and_is_refused(scope):
    """The result is held at its outbox write, after its gate (X's lock held) and its
    status claim, before its commit. A create of X waits on X's lock, then judges the
    committed ledger, where A holds X, and is refused."""
    sc, b = scope, scope.base
    a, x, request = await _dynamic_booking(sc)
    _, e, _ = sc.devices
    with _result_patched(x, request):
        one, two, waited = await _staged(
            sc, result(a, [x]), create(sc, 1, [x], b + 2 * H, b + 3 * H), where="commit"
        )

    assert waited is True
    assert one.status == ReservationStatus.ACTIVE
    assert isinstance(two, WindowConflict), two
    assert two.detail == CREATE_REFUSAL.format(d=x)
    assert await _status_and_devices(sc, a) == (ReservationStatus.ACTIVE, {e, x})
    assert await sc.overlapping_pairs() == []


async def test_a_result_fails_its_booking_over_a_hold_committed_before_the_rule(scope):
    """A booking of X committed before the rule shipped holds X over [b + 2h, b + 3h):
    the result does not attach X; A lands FAILED and holds nothing."""
    sc, b = scope, scope.base
    a, x, request = await _dynamic_booking(sc)
    _, e, _ = sc.devices
    held = await sc.insert(sc.owners[1], [x], b + 2 * H, b + 3 * H)
    with _result_patched(x, request):
        row = await _run(sc.sessions, result(a, [x]))

    assert row.status == ReservationStatus.FAILED
    assert await _status_and_devices(sc, a) == (ReservationStatus.FAILED, {e})
    assert await _status_and_devices(sc, held) == (ReservationStatus.PENDING, {x})
    assert await sc.overlapping_pairs() == []


async def test_random_creates_racing_a_provision_result_never_overlap(scope):
    """Seeded runs: the result and five creates of X (some over A's window, some
    outside it) start together, each pausing a random moment before its commit (the
    result at its outbox write, a create inside its conflict check)."""
    sc = scope
    seen = {"result-active": 0, "create-kept": 0, "create-refused": 0}
    for seed in range(10):
        rng = random.Random(1964 + seed)
        await sc.wipe_owned()
        b = sc.base
        a, x, request = await _dynamic_booking(sc)
        calls = [("result", result(a, [x]), rng.uniform(0, 0.04))]
        for _ in range(5):
            start = b + rng.choice([-2, 1, 3, 5, 6]) * H
            calls.append(("create", create(sc, 5, [x], start, start + H), rng.uniform(0, 0.04)))
        start_line = asyncio.Event()

        async def go(kind, call, pause):
            (_COMMIT_PAUSE if kind == "result" else _PAUSE).set(pause)
            await start_line.wait()
            return await _run(sc.sessions, call)

        with _result_patched(x, request):
            tasks = [asyncio.create_task(go(*c)) for c in calls]
            start_line.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 6 * WAIT_SECONDS)

        for (kind, _, _), outcome in zip(calls, results, strict=True):
            if kind == "result":
                assert outcome.status == ReservationStatus.ACTIVE, (seed, outcome)
                seen["result-active"] += 1
            else:
                assert isinstance(outcome, (Reservation, WindowConflict)), (seed, outcome)
                seen["create-kept" if isinstance(outcome, Reservation) else "create-refused"] += 1
        assert await sc.overlapping_pairs() == [], (seed, results)
    # Not vacuous: every result activated, and creates were both kept and refused.
    assert seen["result-active"] == 10
    assert seen["create-kept"] and seen["create-refused"], seen


# --- a device made exclusive between a writer's read and its lock (issue #1965) -----


async def test_a_writer_that_read_a_device_shared_reports_the_hold_it_made(scope, caplog):
    """W1, a create of D over [b, b + 2h), reads D shared and is held between that read
    and its lock. An admin makes D's template exclusive; W2, a create of D over
    [b + 1h, b + 3h), reads D exclusive, finds no holder, and commits. W1 then locks D,
    judges it shared from its read, and commits: the pair stands, by decision, and W1's
    read again after its commit reports it, naming both reservations."""
    sc, b = scope, scope.base
    d, _, _ = sc.devices
    flag = {"exclusive": False}

    async def fetch(ids, token):
        answer = [
            {
                "id": str(dev),
                "name": f"live-{str(dev)[:6]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": flag["exclusive"],
            }
            for dev in ids
        ]
        gate = _HELD.get()
        if gate is not None and not gate.reached.is_set():
            await gate.hold("read")
        return answer

    w1 = create(sc, 0, [d], b, b + 2 * H)
    w2_create = create(sc, 1, [d], b + H, b + 3 * H)

    async def flip_then_w2(s):
        flag["exclusive"] = True
        return await w2_create(s)

    with (
        _patched(),
        patch(f"{SVC}._fetch_devices", new=fetch),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        one, two, waited = await _staged(sc, w1, flip_then_w2, where="read")

    assert isinstance(one, Reservation), one
    assert isinstance(two, Reservation), two
    assert waited is False
    pairs = await sc.overlapping_pairs()
    assert {(p[1], p[2]) for p in pairs} == {(one.id, two.id), (two.id, one.id)}
    reports = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "reservation_exclusive_hold_overlap"
    ]
    assert [(r.reservation_id, r.other_reservation_id, r.device_id) for r in reports] == [
        (str(one.id), str(two.id), str(d))
    ]


# --- what a writer's transaction holds when it ends -------------------------------


async def _advisory_locks_held(s) -> int:
    return (
        await s.execute(
            text(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
        )
    ).scalar_one()


async def test_a_result_that_loses_its_claim_holds_no_device_lock(scope):
    """The result is held inside its gate, X's lock held; a cancel of A commits
    meanwhile (it takes no device lock, so it does not wait). The result's status claim
    then loses, and the result answers with its session holding no advisory lock: the
    rollback after the lost claim ended the transaction the gate's locks belong to."""
    sc = scope
    a, x, request = await _dynamic_booking(sc)
    _, e, _ = sc.devices

    async def probe(s):
        row, applied = await svc.apply_provision_result(s, a, succeeded=True, device_ids=[x])
        return row.status, applied, await _advisory_locks_held(s)

    def cancel(s):
        return svc.cancel_reservation(s, a, sc.owners[0], "t")

    with _result_patched(x, request):
        one, [two], waited = await _staged_many(sc, probe, [cancel], Gate("check"))

    assert waited == [False]
    assert two.status == ReservationStatus.CANCELLED
    assert one == (ReservationStatus.CANCELLED, False, 0), one
    assert await _status_and_devices(sc, a) == (ReservationStatus.CANCELLED, {e})


async def test_a_report_whose_lookup_fails_leaves_the_writers_session_usable(scope, caplog):
    """A create reads D shared, then exclusive again after its commit, and its report's
    ledger lookup fails with a real database error. The report runs in a session of
    its own: the create answers its row, its own session still runs statements, and no
    transaction is left open on its engine, neither the report's nor the writer's,
    which ended before the report (issue #2013)."""
    sc, b = scope, scope.base
    d, _, _ = sc.devices
    await sc.insert(sc.owners[1], [d], b, b + 2 * H)
    reads: list[list[uuid.UUID]] = []

    async def fetch(ids, token):
        reads.append(list(ids))
        return [
            {
                "id": str(dev),
                "name": f"live-{str(dev)[:6]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": len(reads) > 1,
            }
            for dev in ids
        ]

    async def failing_lookup(db, *args, **kwargs):
        await db.execute(text("SELECT 1 / 0"))

    tag = f"booking-race-report-{uuid.uuid4().hex}"
    engine = _make_engine(application_name=tag)
    try:
        with (
            _patched(),
            patch(f"{SVC}._fetch_devices", new=fetch),
            patch(f"{SVC}._holding_windows", new=failing_lookup),
            caplog.at_level(logging.WARNING, logger=svc.logger.name),
        ):
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                made = await create(sc, 0, [d], b, b + 2 * H)(s)
                async with sc.sessions() as watcher:
                    open_transactions = (
                        await watcher.execute(
                            text(
                                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a "
                                "AND state LIKE 'idle in transaction%'"
                            ),
                            {"a": tag},
                        )
                    ).scalar_one()
                assert (await s.execute(text("SELECT 1"))).scalar_one() == 1
                assert made.status == ReservationStatus.PENDING
                assert [uuid.UUID(str(i)) for i in made.device_ids] == [d]
    finally:
        await engine.dispose()

    assert reads == [[d], [d]]
    assert open_transactions == 0
    [failed] = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "reservation_exclusive_recheck_failed"
    ]
    assert failed.error_class == "DataError"
    assert "division" not in failed.getMessage()
