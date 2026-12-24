"""One L1 key and one L2 key hold at most one live row (issue #2029).

Invariant (the owner's decision on #2029): a row that is not RELEASED is the only such
row of its key, and the database is the arbiter of it: on L1
`uq_l1_live_per_res_switch_pair` over (reservation, switch, canonical port pair), on L2
`uq_l2_live_per_res_switch_port_vlan` over (reservation, switch, port, allocation)
(WIRE-LEDGER-3). Here, on the SQLite the unit suites run on, which enforces the models'
partial unique indexes as PostgreSQL does:

1. each index refuses a second live row of a key in every pair of live statuses with
   SQLSTATE 23505, and takes a RELEASED row beside a live one and rows of other keys;
   on L2 a port takes one live row on each of two allocations;
2. each insert branch of both ledgers (tests/_ledger_live_key_races.py) that loses its
   insert to another writer's live row of the key, committed between the branch's reads
   and its insert, is refused by the index for real, rolls back, and writes on the
   winner through its update branch: the key ends with one live row in the state the
   serial order (the winner first) leaves, written out per pair; the same pairs run
   serially end the same; rows of other reservations and other keys are unchanged;
3. a call whose every write is refused raises `LiveRowWriteRefused` after exactly
   three rounds having written nothing (an L1 connect logs
   `l1_connect_insert_lost_twice` instead, its bound since #2026), a call refused on
   its first two rounds writes its row on the third, and a refusal that is not a
   unique violation is raised, not retried. All are simulated (the index cannot be
   made to refuse three times in a row, nor to refuse with another SQLSTATE);
4. an L2 writer that names an allocation writes the port's row on that allocation when
   the port has one, and never moves another row of the port onto it; a retry's failure
   write whose move would give a key a second live row is written without the move;
5. the settle step of migration 0030 on ledgers as they stood before #2029, every
   layout of tests/_ledger_live_key_fold_cases.py, run twice, then the index refuses.

The same races run with two PostgreSQL sessions, and the migration on a real schema, in
test_ledger_one_live_row_per_key_live_pg.py.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l1_assignment_service as l1
from app.services import l2_membership_service as l2
from app.services import ledger_live_key
from app.services.ledger_live_key import LIVE_ROW_ROUNDS, LiveRowWriteRefused
from herd_common.db_refusal import sqlstate_of
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _ledger_live_key_fold_cases as fold
from tests import _ledger_live_key_races as races
from tests._ledger_live_key_index import drop_live_key_indexes
from tests._wiring_state_row import give_state_row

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


MODELS = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment}


async def _allocation(res, sw, vlan_id=100, status="ACTIVE") -> uuid.UUID:
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=res,
            fabric_id=uuid.uuid4(),
            vlan_id=vlan_id,
            switch_device_ids=[str(sw)],
            defined_switch_ids=[str(sw)],
            status=status,
        )
        s.add(va)
        await s.commit()
        return va.id


def _cols(layer, res, sw, va=None) -> dict:
    if layer == "l1":
        return {"reservation_id": res, "switch_device_id": sw, "port_a": "1/1", "port_b": "1/2"}
    return {
        "reservation_id": res,
        "switch_device_id": sw,
        "port": races.PORT,
        "vlan_assignment_id": va,
    }


# A creation time older than any server default this run writes. SQLite stores the
# server default `CURRENT_TIMESTAMP` to the second, so two rows inserted in one test
# tie on `created_at` and `KEY_ROW_ORDER` then falls to their random ids: a test whose
# meaning needs one row first in that order gives it this time.
OLDER = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _insert(
    layer, res, sw, status, *, intended=None, va=None, last_error=None, created_at=None
):
    async with TestSessionLocal() as s:
        row = MODELS[layer](
            status=status,
            intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
            attempts=1 if status == "FAILED" else 0,
            last_error=last_error,
            **({"created_at": created_at} if created_at is not None else {}),
            **_cols(layer, res, sw, va),
        )
        s.add(row)
        await s.commit()
        return row.id


async def _rows(layer, **where) -> list:
    model = MODELS[layer]
    async with TestSessionLocal() as s:
        stmt = select(model).where(*(getattr(model, c) == v for c, v in where.items()))
        return list((await s.execute(stmt)).scalars().all())


def _values(r) -> tuple:
    return (r.status, r.intended, r.attempts, r.last_error)


async def _snapshot(layer) -> dict:
    """Every row of the layer, every column."""
    return {
        r.id: {c.name: getattr(r, c.name) for c in r.__table__.columns} for r in await _rows(layer)
    }


# --- 1. the indexes -------------------------------------------------------------------

LIVE = [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")]


@pytest.mark.parametrize("layer", races.LAYERS)
@pytest.mark.parametrize("first", LIVE, ids=lambda p: "-".join(p))
@pytest.mark.parametrize("second", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_refuses_a_second_live_row_of_a_key(layer, first, second):
    res, sw = uuid.uuid4(), uuid.uuid4()
    va = await _allocation(res, sw)
    await _insert(layer, res, sw, first[0], intended=first[1], va=va)
    with pytest.raises(IntegrityError) as refused:
        await _insert(layer, res, sw, second[0], intended=second[1], va=va)
    assert sqlstate_of(refused.value) == "23505"
    assert len([r for r in await _rows(layer) if r.status != "RELEASED"]) == 1


@pytest.mark.parametrize("layer", races.LAYERS)
@pytest.mark.parametrize("live", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_takes_released_rows_beside_a_live_one_and_other_keys(layer, live):
    """A RELEASED row on either side of a live one, and a live row of another
    reservation on the same switch, of the same reservation on another switch, and (L2)
    of the same port on another allocation, the owner's decision on #2029."""
    res, sw = uuid.uuid4(), uuid.uuid4()
    va = await _allocation(res, sw)
    await _insert(layer, res, sw, "RELEASED", va=va)
    await _insert(layer, res, sw, live[0], intended=live[1], va=va)
    await _insert(layer, res, sw, "RELEASED", va=va)
    others = [(uuid.uuid4(), sw), (res, uuid.uuid4())]
    for other_res, other_sw in others:
        # Not ACTIVE beside ACTIVE: the ACTIVE-only index spans reservations.
        status = "FAILED" if live[0] == "ACTIVE" else live[0]
        await _insert(
            layer,
            other_res,
            other_sw,
            status,
            intended=live[1],
            va=await _allocation(other_res, other_sw),
        )
    if layer == "l2":
        await _insert(layer, res, sw, live[0], intended=live[1], va=await _allocation(res, sw))
    rows = await _rows(layer, reservation_id=res, switch_device_id=sw)
    assert len([r for r in rows if r.status != "RELEASED"]) == (2 if layer == "l2" else 1)


# --- 2. each insert branch losing its insert to another writer --------------------------


async def _foreign_rows(key: races.Key) -> None:
    """Rows of other keys beside the raced one: another reservation on the same switch
    and the same pair (L1) or port (L2), and the same reservation on another switch.
    (A row of the same port on another allocation is not foreign to an L2 writer, which
    reads a port's rows by (reservation, switch, port), the #1413 model; section 4.)"""
    other_res, other_sw = uuid.uuid4(), uuid.uuid4()
    for res, sw in ((other_res, key.sw), (key.res, other_sw)):
        for status in ("FAILED", "RELEASED"):
            await _insert(
                key.layer,
                res,
                sw,
                status,
                intended="RELEASED",
                va=await _allocation(res, sw),
                last_error="foreign",
            )


async def _live_rows_of_key(key: races.Key) -> list:
    where = {"reservation_id": key.res, "switch_device_id": key.sw}
    if key.layer == "l2":
        where["vlan_assignment_id"] = key.va
    return [r for r in await _rows(key.layer, **where) if r.status != "RELEASED"]


async def _foreign_snapshot(key: races.Key) -> dict:
    live = {r.id for r in await _live_rows_of_key(key)}
    every = await _snapshot(key.layer)
    return {
        rid: row
        for rid, row in every.items()
        if rid not in live
        and not (
            row["reservation_id"] == key.res
            and row["switch_device_id"] == key.sw
            and row.get("vlan_assignment_id", key.va) == key.va
        )
    }


@pytest.mark.parametrize("pair", races.PAIRS, ids=[races.pair_id(p) for p in races.PAIRS])
async def test_an_insert_that_loses_to_another_writers_row_writes_through_its_update_branch(
    pair,
):
    layer, loser, winner = pair
    key = races.Key(layer)
    await key.allocation(TestSessionLocal)
    await _foreign_rows(key)
    before = await _foreign_snapshot(key)
    _row, inserts = await races.race(TestSessionLocal, key, loser, winner)
    assert inserts[:1] == [False], "the loser's first insert was refused by the index"
    live = await _live_rows_of_key(key)
    assert len(live) == 1, "one live row for the key"
    assert _values(live[0]) == races.SERIAL[layer][(loser, winner)]
    assert await _foreign_snapshot(key) == before


@pytest.mark.parametrize("pair", races.PAIRS, ids=[races.pair_id(p) for p in races.PAIRS])
async def test_the_same_writers_run_serially_end_as_the_serial_order(pair):
    layer, loser, winner = pair
    key = races.Key(layer)
    await key.allocation(TestSessionLocal)
    await races.serial(TestSessionLocal, key, loser, winner)
    live = await _live_rows_of_key(key)
    assert len(live) == 1
    assert _values(live[0]) == races.SERIAL[layer][(loser, winner)]


# --- 3. exhaustion and other refusals -----------------------------------------------------


def _always_refused(service):
    async def refused(db, row, what):
        await db.rollback()
        return False

    return patch.object(service, "insert_live_row", new=refused)


@pytest.mark.parametrize(
    ("layer", "writer"),
    [
        ("l1", "build-failure"),
        ("l1", "release-failure"),
        ("l2", "build"),
        ("l2", "build-failure"),
        ("l2", "release-failure"),
    ],
)
async def test_a_write_refused_on_every_round_raises_and_writes_nothing(layer, writer):
    key = races.Key(layer)
    await key.allocation(TestSessionLocal)
    calls = []
    service = races.SERVICES[layer]

    async def counted(db, row, what):
        calls.append(row)
        await db.rollback()
        return False

    with patch.object(service, "insert_live_row", new=counted):
        async with TestSessionLocal() as s:
            with pytest.raises(LiveRowWriteRefused):
                await races.WRITERS[writer](key, s)
    assert LIVE_ROW_ROUNDS == 3
    assert len(calls) == 3
    assert await _rows(layer) == []


# What each writer of the exhaustion table leaves once its insert is admitted.
_LANDED = {
    "build": ("ACTIVE", "ACTIVE", 0, None),
    "build-failure": ("FAILED", "ACTIVE", 3, "loser build"),
    "release-failure": ("FAILED", "RELEASED", 3, "loser removal"),
}


@pytest.mark.parametrize(
    ("layer", "writer"),
    [
        ("l1", "build-failure"),
        ("l1", "release-failure"),
        ("l2", "build"),
        ("l2", "build-failure"),
        ("l2", "release-failure"),
    ],
)
async def test_a_write_refused_on_two_rounds_lands_on_the_third(layer, writer):
    """The round count is the bound, from both sides: a writer whose insert is refused
    on its first two rounds (simulated) and admitted on its third writes its one row,
    raises nothing, and calls the insert three times. With two rounds it would raise
    `LiveRowWriteRefused` here; with four, the exhaustion test above counts four."""
    key = races.Key(layer)
    await key.allocation(TestSessionLocal)
    calls = []
    service = races.SERVICES[layer]
    real = service.insert_live_row

    async def refused_twice(db, row, what):
        calls.append(row)
        if len(calls) < 3:
            await db.rollback()
            return False
        return await real(db, row, what)

    with patch.object(service, "insert_live_row", new=refused_twice):
        async with TestSessionLocal() as s:
            await races.WRITERS[writer](key, s)
    assert len(calls) == 3
    assert [_values(r) for r in await _rows(layer)] == [_LANDED[writer]]


async def test_an_l1_connect_refused_twice_logs_and_records_nothing(caplog):
    """The L1 connect keeps its bound of #2026: one more round, then the
    `l1_connect_insert_lost_twice` line and no row."""
    key = races.Key("l1")
    with _always_refused(l1), caplog.at_level(logging.INFO, logger=l1.__name__):
        async with TestSessionLocal() as s:
            assert await races.WRITERS["build"](key, s) is None
    lost = [
        r for r in caplog.records if getattr(r, "action", None) == "l1_connect_insert_lost_twice"
    ]
    assert [r.levelname for r in lost] == ["WARNING"]
    assert await _rows("l1") == []


@pytest.mark.parametrize("layer", races.LAYERS)
async def test_a_refusal_that_is_not_a_unique_violation_is_raised_not_retried(layer):
    """A refusal the classifier names as another SQLSTATE (simulated: 23502, NOT NULL)
    is rolled back and raised from the first round; nothing is written and no second
    round runs."""
    key = races.Key(layer)
    await key.allocation(TestSessionLocal)
    await give_state_row(TestSessionLocal, key.res)
    commits = []

    async def commit_refused():
        commits.append(1)
        raise IntegrityError("INSERT", {}, Exception("refused"))

    with patch.object(ledger_live_key, "sqlstate_of", return_value="23502"):
        async with TestSessionLocal() as s:
            with patch.object(s, "commit", new=commit_refused), pytest.raises(IntegrityError):
                await key.failure(s, "ACTIVE", 1, "refused")
    assert commits == [1]
    assert await _rows(layer) == []


async def test_an_l1_flip_that_loses_to_another_reservations_connect_goes_round():
    """The FAILED flip of a successful connect is refused too: another reservation's
    connect of the pair commits its ACTIVE row between this connect's reads and its
    flip (the active-pair index). The flip rolls back and the record runs once more from
    the read, which supersedes that row (WIRE-LEDGER-11) and flips this reservation's
    row ACTIVE. Before #2029 the flip's IntegrityError was raised to the caller."""
    key = races.Key("l1")
    other = races.Key("l1", sw=key.sw)
    own = await _insert("l1", key.res, key.sw, "FAILED", intended="ACTIVE", last_error="add")
    real = l1._find_reusable_failed
    ran = []

    async def read_then_other_connects(*args, **kwargs):
        row = await real(*args, **kwargs)
        if not ran:
            ran.append(1)
            async with TestSessionLocal() as s:
                await other.build(s)
        return row

    with patch.object(l1, "_find_reusable_failed", new=read_then_other_connects):
        async with TestSessionLocal() as s:
            row = await key.build(s)
    assert ran and row.id == own
    rows = {r.reservation_id: _values(r) for r in await _rows("l1")}
    assert rows == {
        key.res: ("ACTIVE", "ACTIVE", 1, None),
        other.res: ("RELEASED", "RELEASED", 0, None),
    }


def _insert_on_allocation_after(service_fn_name, va, res, sw, *, status="FAILED"):
    """Patch `l2.<service_fn_name>` so that, right after its first call returns, another
    writer's live row of the port on allocation `va` is committed: a writer that never
    saw this one's read (simulated by a plain insert)."""
    real = getattr(l2, service_fn_name)
    ran = []

    async def read_then_insert(*args, **kwargs):
        found = await real(*args, **kwargs)
        if not ran:
            ran.append(1)
            await _insert("l2", res, sw, status, intended="RELEASED", va=va, last_error="other")
        return found

    return patch.object(l2, service_fn_name, new=read_then_insert), ran


@pytest.mark.parametrize("y_status", ["RELEASED", "ACTIVE"])
@pytest.mark.parametrize("frozen", [False, True], ids=["join", "frozen-join"])
async def test_an_l2_join_whose_move_loses_to_a_row_on_its_allocation_goes_round(frozen, y_status):
    """The port's one FAILED row is on allocation Y, so a join on X takes it and moves it
    onto X (the flip, or on a frozen reservation the park); with Y still ACTIVE it parks
    the row on Y and inserts its own on X. Another writer's live row of the port on X is
    committed between the read and the write: the move or the insert is refused by the
    one-live-row index, the session rolls back, and the next round takes the row on X
    (`_allocation_first`), flipping it ACTIVE or parking it; Y's row is unchanged.
    Before #2029 the move was not refused and left two live rows on X. Y's row is the
    older, so `KEY_ROW_ORDER` alone would take it again on every round."""
    res, sw, va_x, va_y = await _two_allocations(y_status)
    y = await _insert(
        "l2", res, sw, "FAILED", intended="ACTIVE", va=va_y, last_error="add y", created_at=OLDER
    )
    if frozen:
        async with TestSessionLocal() as s:
            await l1.freeze_reservation_wiring(s, res)
    racer, ran = _insert_on_allocation_after("_find_reusable_failed", va_x, res, sw)
    with racer:
        async with TestSessionLocal() as s:
            row = await l2.record_l2_membership_active(s, res, va_x, sw, races.PORT)
    assert ran
    on_x = [r for r in await _rows("l2", vlan_assignment_id=va_x) if r.status != "RELEASED"]
    assert [r.id for r in on_x] == [row.id]
    expect = (
        ("FAILED", "RELEASED", 1, l2.FROZEN_JOIN_PENDING_REMOVAL)
        if frozen
        else ("ACTIVE", "ACTIVE", 1, None)
    )
    assert _values(on_x[0]) == expect
    async with TestSessionLocal() as s:
        got_y = await s.get(L2PortAssignment, y)
    assert (got_y.vlan_assignment_id, *_values(got_y)) == (va_y, "FAILED", "ACTIVE", 1, "add y")


@pytest.mark.parametrize("y_status", ["RELEASED", "ACTIVE"])
async def test_an_l2_failure_by_key_whose_move_loses_to_a_row_on_its_allocation_goes_round(
    y_status,
):
    """A release failure on X finds only the port's row on Y and would move it onto X, or
    with Y still ACTIVE leave it and insert its own; another writer's live row on X lands
    between its read and its write. The move or the insert is refused, the round goes
    again, and the failure is written on the row on X; Y's row is unchanged. Y's row is
    the older, so `KEY_ROW_ORDER` alone would take it again on every round."""
    res, sw, va_x, va_y = await _two_allocations(y_status)
    y = await _insert(
        "l2", res, sw, "FAILED", intended="ACTIVE", va=va_y, last_error="add y", created_at=OLDER
    )
    real_execute_calls = []
    from sqlalchemy.ext.asyncio import AsyncSession

    real_execute = AsyncSession.execute

    async def execute_then_insert(self, stmt, *args, **kwargs):
        result = await real_execute(self, stmt, *args, **kwargs)
        if not real_execute_calls and getattr(stmt, "is_select", False):
            real_execute_calls.append(1)
            await _insert("l2", res, sw, "FAILED", intended="RELEASED", va=va_x, last_error="other")
        return result

    with patch.object(AsyncSession, "execute", new=execute_then_insert):
        async with TestSessionLocal() as s:
            row = await l2.record_l2_failed(
                s, res, va_x, sw, races.PORT, 2, "removal failed", intended="RELEASED"
            )
    assert real_execute_calls
    on_x = [r for r in await _rows("l2", vlan_assignment_id=va_x) if r.status != "RELEASED"]
    assert [r.id for r in on_x] == [row.id]
    assert _values(on_x[0]) == ("FAILED", "RELEASED", 3, "removal failed")
    async with TestSessionLocal() as s:
        got_y = await s.get(L2PortAssignment, y)
    assert (got_y.vlan_assignment_id, *_values(got_y)) == (va_y, "FAILED", "ACTIVE", 1, "add y")


# --- 4. an L2 writer that names an allocation -------------------------------------------


async def _two_allocations(y_status="ACTIVE"):
    """X, ACTIVE, and Y: ACTIVE, so no writer moves a pending join off it, or RELEASED, so
    a pending join on it is still moved onto X (WIRE-LEDGER-3)."""
    res, sw = uuid.uuid4(), uuid.uuid4()
    return res, sw, await _allocation(res, sw, 100), await _allocation(res, sw, 200, y_status)


async def test_a_join_flips_the_ports_row_on_its_own_allocation_and_leaves_the_other():
    """The port holds a FAILED row on allocation Y (older, first in the key order) and
    one on X. A join on X flips X's row ACTIVE; Y's row keeps owing its own removal.
    Before #2029 the join took Y's row and moved it onto X, which the index now
    refuses on every round. Y's creation time is set, not the server default, so it is
    first in `KEY_ROW_ORDER` on every run."""
    res, sw, va_x, va_y = await _two_allocations()
    y = await _insert(
        "l2", res, sw, "FAILED", intended="RELEASED", va=va_y, last_error="old", created_at=OLDER
    )
    x = await _insert("l2", res, sw, "FAILED", intended="ACTIVE", va=va_x, last_error="add")
    async with TestSessionLocal() as s:
        row = await l2.record_l2_membership_active(s, res, va_x, sw, races.PORT)
    assert row.id == x
    async with TestSessionLocal() as s:
        assert _values(await s.get(L2PortAssignment, x))[:2] == ("ACTIVE", "ACTIVE")
        got = await s.get(L2PortAssignment, y)
        assert (got.vlan_assignment_id, *_values(got)) == (va_y, "FAILED", "RELEASED", 1, "old")


async def test_a_frozen_join_parks_the_ports_row_on_its_own_allocation():
    """The port holds a FAILED row on allocation Y (older, first in the key order) and
    one on X, and the reservation is frozen. A join on X parks X's row for removal;
    Y's row is unchanged."""
    res, sw, va_x, va_y = await _two_allocations()
    y = await _insert(
        "l2", res, sw, "FAILED", intended="ACTIVE", va=va_y, last_error="add y", created_at=OLDER
    )
    x = await _insert("l2", res, sw, "FAILED", intended="ACTIVE", va=va_x, last_error="add x")
    async with TestSessionLocal() as s:
        await l1.freeze_reservation_wiring(s, res)
    async with TestSessionLocal() as s:
        row = await l2.record_l2_membership_active(s, res, va_x, sw, races.PORT)
    assert row.id == x
    async with TestSessionLocal() as s:
        got_x, got_y = await s.get(L2PortAssignment, x), await s.get(L2PortAssignment, y)
    assert (got_x.vlan_assignment_id, *_values(got_x)) == (
        va_x,
        "FAILED",
        "RELEASED",
        1,
        l2.FROZEN_JOIN_PENDING_REMOVAL,
    )
    assert (got_y.vlan_assignment_id, *_values(got_y)) == (va_y, "FAILED", "ACTIVE", 1, "add y")


async def test_a_failure_by_key_is_written_on_the_ports_row_on_its_allocation():
    """The port holds an ACTIVE row on Y (first in the key order) and a FAILED row on X.
    A release failure on X is written on X's row; the ACTIVE row on Y is unchanged."""
    res, sw, va_x, va_y = await _two_allocations()
    y = await _insert("l2", res, sw, "ACTIVE", va=va_y)
    x = await _insert("l2", res, sw, "FAILED", intended="RELEASED", va=va_x, last_error="old")
    async with TestSessionLocal() as s:
        row = await l2.record_l2_failed(s, res, va_x, sw, races.PORT, 2, "new", intended="RELEASED")
    assert row.id == x
    async with TestSessionLocal() as s:
        assert _values(await s.get(L2PortAssignment, x)) == ("FAILED", "RELEASED", 3, "new")
        assert _values(await s.get(L2PortAssignment, y)) == ("ACTIVE", "ACTIVE", 0, None)


async def test_a_retry_failure_whose_move_the_index_refuses_keeps_the_rows_allocation(caplog):
    """A retry's failure write by row id names allocation X for a row on Y, and the port
    already holds a live row on X: the move is refused by the index, so the failure is
    written on the row with its allocation kept, one WARNING line says so, and the row
    on X is unchanged. Y is RELEASED: a row on an ACTIVE Y is not moved at all."""
    res, sw, va_x, va_y = await _two_allocations("RELEASED")
    y = await _insert("l2", res, sw, "FAILED", intended="ACTIVE", va=va_y, last_error="add")
    x = await _insert("l2", res, sw, "ACTIVE", va=va_x)
    with caplog.at_level(logging.WARNING, logger=l2.__name__):
        async with TestSessionLocal() as s:
            row = await l2.record_l2_failed(
                s, res, va_x, sw, races.PORT, 2, "add again", intended="ACTIVE", row_id=y
            )
    assert row.id == y
    async with TestSessionLocal() as s:
        got = await s.get(L2PortAssignment, y)
        assert (got.vlan_assignment_id, *_values(got)) == (va_y, "FAILED", "ACTIVE", 3, "add again")
        assert _values(await s.get(L2PortAssignment, x)) == ("ACTIVE", "ACTIVE", 0, None)
    kept = [r for r in caplog.records if getattr(r, "action", None) == "l2_failure_kept_allocation"]
    assert len(kept) == 1


async def test_a_retry_failure_with_a_free_allocation_still_moves_the_row():
    res, sw, va_x, va_y = await _two_allocations("RELEASED")
    y = await _insert("l2", res, sw, "FAILED", intended="ACTIVE", va=va_y, last_error="add")
    async with TestSessionLocal() as s:
        await l2.record_l2_failed(
            s, res, va_x, sw, races.PORT, 1, "add again", intended="ACTIVE", row_id=y
        )
    async with TestSessionLocal() as s:
        assert (await s.get(L2PortAssignment, y)).vlan_assignment_id == va_x


# --- 5. the settle step of migration 0030 ---------------------------------------------


def _upgrade(conn):
    with Operations.context(MigrationContext.configure(conn)):
        fold.migration.upgrade()


def _downgrade(conn):
    with Operations.context(MigrationContext.configure(conn)):
        fold.migration.downgrade()


def _indexes(conn) -> dict[str, set[str]]:
    inspector = sa.inspect(conn)
    return {
        table: {i["name"] for i in inspector.get_indexes(table) if i["name"].startswith("uq_")}
        for table in (fold.migration.L1_TABLE, fold.migration.L2_TABLE)
    }


BEFORE_2029 = {
    "l1_connection_assignments": {"uq_l1_active_per_switch_pair"},
    "l2_port_assignments": {"uq_l2_active_per_switch_port_vlan"},
}
AFTER_2029 = {
    "l1_connection_assignments": {"uq_l1_active_per_switch_pair", "uq_l1_live_per_res_switch_pair"},
    "l2_port_assignments": {
        "uq_l2_active_per_switch_port_vlan",
        "uq_l2_live_per_res_switch_port_vlan",
    },
}


async def test_migration_0030_settles_every_layout_runs_twice_and_downgrades():
    await drop_live_key_indexes(test_engine)
    async with test_engine.begin() as conn:
        ids = await conn.run_sync(fold.seed)
    async with test_engine.connect() as conn:
        before = await conn.run_sync(fold.read)
        assert await conn.run_sync(_indexes) == BEFORE_2029
    for _ in range(2):
        async with test_engine.begin() as conn:
            await conn.run_sync(_upgrade)
        async with test_engine.connect() as conn:
            after = await conn.run_sync(fold.read)
            assert await conn.run_sync(_indexes) == AFTER_2029
        fold.check(before, after, ids)
    # The indexes the upgrade built refuse a second live row of a settled key.
    for case in ("l1-three-rows", "l2-active-beside-a-pending-removal"):
        model = MODELS[fold.CASES[case]["layer"]]
        with pytest.raises(IntegrityError) as refused:
            async with TestSessionLocal() as s:
                s.add(model(status="FAILED", intended="ACTIVE", attempts=0, **fold.key_of(case)))
                await s.commit()
        assert sqlstate_of(refused.value) == "23505"
    # The downgrade drops only the two indexes and keeps every row as the upgrade left it.
    async with test_engine.begin() as conn:
        await conn.run_sync(_downgrade)
    async with test_engine.connect() as conn:
        assert await conn.run_sync(_indexes) == BEFORE_2029
        assert await conn.run_sync(fold.read) == after


@pytest.mark.parametrize("layer", races.LAYERS)
def test_the_migrations_tables_and_keys_are_the_models(layer):
    model = MODELS[layer]
    table = fold.TABLES[layer]()
    assert table.name == model.__tablename__
    assert set(table.c.keys()) <= set(model.__table__.c.keys())
    index_name = fold.migration.L1_LIVE_INDEX if layer == "l1" else fold.migration.L2_LIVE_INDEX
    key = fold.migration.L1_KEY if layer == "l1" else fold.migration.L2_KEY
    (index,) = [i for i in model.__table__.indexes if i.name == index_name]
    assert tuple(c.name for c in index.columns) == key
    assert index.unique


def test_the_frozen_reasons_are_the_services():
    assert fold.migration.JOIN_UNDO_PENDING_REMOVAL == l2.JOIN_UNDO_PENDING_REMOVAL
    assert fold.migration.FROZEN_JOIN_PENDING_REMOVAL == l2.FROZEN_JOIN_PENDING_REMOVAL


def test_the_settle_rule_on_its_own():
    """The pure rule, on rows written out here: a pending removal beats an ACTIVE row,
    which beats a pending build; among pending removals the ranked reasons come first in
    their order, then the key order; attempts are the largest of the rows of the kept
    direction (an ACTIVE row keeps its own)."""
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(i, status, intended, attempts, reason=None):
        return {
            "id": i,
            "status": status,
            "intended": intended,
            "attempts": attempts,
            "last_error": reason,
            "created_at": now + timedelta(minutes=i),
        }

    settle = fold.migration.settle_key
    rank = fold.migration.L2_REMOVAL_REASON_RANK
    kept, values, released = settle([row(1, "ACTIVE", "ACTIVE", 0), row(2, "FAILED", "ACTIVE", 7)])
    assert (kept["id"], values["attempts"], released) == (1, 0, [2])
    kept, values, released = settle(
        [
            row(1, "ACTIVE", "ACTIVE", 0),
            row(2, "FAILED", "ACTIVE", 7),
            row(3, "FAILED", "RELEASED", 2),
            row(4, "FAILED", "RELEASED", 5),
        ]
    )
    assert (kept["id"], values["attempts"], released) == (3, 5, [1, 2, 4])
    kept, values, released = settle(
        [
            row(1, "FAILED", "RELEASED", 1, "plain"),
            row(2, "FAILED", "RELEASED", 1, rank[1]),
            row(3, "FAILED", "RELEASED", 1, rank[0]),
        ],
        rank,
    )
    assert (kept["id"], released) == (3, [1, 2])
    kept, values, released = settle(
        [row(1, "FAILED", "RELEASED", 1, rank[0]), row(2, "FAILED", "RELEASED", 1, rank[0])],
        rank,
    )
    assert (kept["id"], released) == (1, [2])
    kept, values, released = settle([row(1, "FAILED", "ACTIVE", 1), row(2, "FAILED", "ACTIVE", 3)])
    assert (kept["id"], values["attempts"], released) == (1, 3, [2])
    assert values["claimed_until"] is None
