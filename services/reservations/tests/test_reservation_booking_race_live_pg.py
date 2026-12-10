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
the interleaving FORCED, not left to timing: the first writer is held inside
`_assert_no_window_conflicts`, after its conflict read passed and before its commit,
until the second writer has either finished or is seen waiting on a lock in
`pg_stat_activity` (under its own application name). Then the first is released. Cases:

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
  - many-task random runs of creates, adds, extensions, and combined add-and-extend
    edits over a few devices, each writer pausing a random moment between its conflict
    read and its commit, with no deadlock and no other error.

After every case a direct read of the ledger (a self-join of `reservation_devices` and
`reservations`) finds no two holding rows of any of the test's devices that overlap.

Gate-ledger scoping follows test_reservation_patch_race_live_pg.py (issue #819): random
owners and device ids, bystander rows of the same devices seeded and asserted untouched,
every other reservation snapshotted before and after, own rows and outbox events deleted
in a finally. Rows start 30 hours ahead so a live sweeper never activates them.
"""

from __future__ import annotations

import asyncio
import contextvars
import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from app.services.reservation_service import (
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

    async def insert(self, owner, devices, start, end, status=ReservationStatus.PENDING):
        rid = uuid.uuid4()
        async with self.sessions() as s:
            s.add(
                Reservation(
                    id=rid,
                    user_id=owner,
                    device_ids=[str(d) for d in devices],
                    topology_type=TopologyType.PHYSICAL,
                    purpose="live booking race",
                    start_time=start,
                    end_time=end,
                    status=status,
                )
            )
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
    """Where the held writer stops: "check", inside its conflict check once the read
    passed; "commit", at its outbox write, after its status guard locked the row and
    before its commit (a PATCH only)."""

    def __init__(self, where="check"):
        self.where = where
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def hold(self, where):
        if where == self.where:
            self.reached.set()
            await asyncio.wait_for(self.release.wait(), WAIT_SECONDS)


# The writer held at its gate, set inside the held writer's own task only.
_HELD: contextvars.ContextVar[Gate | None] = contextvars.ContextVar("held", default=None)
# A pause between a writer's conflict read and its commit, for the random runs.
_PAUSE: contextvars.ContextVar[float] = contextvars.ContextVar("pause", default=0.0)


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
        return await real(*args, **kwargs)

    return enqueue


def _patched():
    return (
        patch(f"{SVC}._fetch_devices", new=_inventory),
        patch(f"{SVC}._assert_no_window_conflicts", new=_gated(svc._assert_no_window_conflicts)),
        patch(f"{SVC}.enqueue_event", new=_gated_outbox(svc.enqueue_event)),
        # Every row is PENDING, so no path writes inventory; a call would be a defect.
        patch(f"{SVC}._update_device_statuses", new=AsyncMock(side_effect=AssertionError)),
    )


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


def edit(sc, owner, rid, *, end=None, devices=None):
    body = ReservationUpdate(end_time=end, device_ids=None if devices is None else list(devices))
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


async def _staged(sc, first, second, where="check"):
    """Run `first` until it reaches its hold point (`Gate`), then `second`, until it has
    either finished or is waiting on a lock; then release `first`. Returns the two
    outcomes and whether `second` was seen waiting."""
    tag = f"booking-race-second-{uuid.uuid4().hex}"
    second_engine = _make_engine(application_name=tag)
    second_sessions = async_sessionmaker(second_engine, expire_on_commit=False)
    gate = Gate(where)

    async def held():
        _HELD.set(gate)
        return await _run(sc.sessions, first)

    first_task = asyncio.create_task(held())
    second_task = None
    try:
        await asyncio.wait_for(gate.reached.wait(), WAIT_SECONDS)
        second_task = asyncio.create_task(_run(second_sessions, second))
        deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
        waited = False
        while not second_task.done():
            if await _second_is_waiting(sc.sessions, tag):
                waited = True
                break
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail("the second writer neither finished nor waited on a lock")
            await asyncio.sleep(0.02)
        gate.release.set()
        one = await asyncio.wait_for(first_task, WAIT_SECONDS)
        two = await asyncio.wait_for(second_task, WAIT_SECONDS)
    finally:
        gate.release.set()
        for t in (first_task, second_task):
            if t is not None and not t.done():
                t.cancel()
        await second_engine.dispose()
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
    p1, p2, p3, p4 = _patched()
    with p1, p2, p3, p4:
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
    p1, p2, p3, p4 = _patched()
    with p1, p2, p3, p4:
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


async def test_random_booking_writers_never_overlap(scope):
    """Seeded runs of eight writers started together over three devices, each pausing
    up to 40 ms between its conflict read and its commit."""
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
            kind = rng.choice(["create", "extend", "add", "add_extend"])
            if kind == "create":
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

        p1, p2, p3, p4 = _patched()
        with p1, p2, p3, p4:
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
    # Not vacuous: a create, an add, and an extension were each kept and refused.
    for kind in ("create", "extend", "add"):
        assert kinds_seen.get(f"{kind}:kept"), kinds_seen
        assert kinds_seen.get(f"{kind}:refused"), kinds_seen
