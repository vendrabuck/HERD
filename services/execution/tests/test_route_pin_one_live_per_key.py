"""One (reservation, switch) key holds at most one live route pin (issue #2007).

Invariant: a route pin that is not RELEASED is the only such pin of its key, and the
database is the arbiter of it: `uq_route_live_per_res_device` (WIRE-LEDGER-3). Here, on
the SQLite the unit suites run on, which enforces the model's partial unique index as
PostgreSQL does:

1. the index refuses a second live pin of a key in every pair of live statuses and
   takes a RELEASED pin beside a live one, and pins of other keys;
2. each insert branch (`record_route_active`'s ACTIVE insert and its frozen park's
   insert, `record_route_failed`'s key insert) that loses its insert to another
   writer's pin of the key, committed between the branch's reads and its insert, is
   refused by the index for real, rolls back, and goes through its update branch
   against the winner: the key ends with one live pin carrying what the serial order
   (the winner first, then the loser) leaves, written out per pair;
3. a call whose every insert is refused raises `LivePinInsertRefused` having written
   nothing, and a refusal that is not a unique violation is raised, not retried. Both
   are simulated (the index cannot be made to refuse three times in a row, nor to
   refuse with another SQLSTATE);
4. the settle step of migration 0029 on a ledger as it stood before #2007, every layout
   of tests/_route_pin_fold_cases.py, run twice; its pure rules on the identity of a
   route.

The same races run with two PostgreSQL sessions, and the migration on a real schema, in
test_route_pin_one_live_per_key_live_pg.py.
"""

import uuid
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services import route_service
from app.services.route_service import LIVE_PIN_INSERT_ATTEMPTS, LivePinInsertRefused
from herd_common.db_refusal import sqlstate_of
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _route_pin_fold_cases as fold
from tests import _route_pin_races as races
from tests._route_pin_index import restore_pre_2007_index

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


RES, RES_2 = uuid.uuid4(), uuid.uuid4()
SW, SW_2 = uuid.uuid4(), uuid.uuid4()


async def _insert(res, sw, status, *, intended=None, routes=None):
    async with TestSessionLocal() as s:
        row = RouteAssignment(
            reservation_id=res,
            device_id=sw,
            routes=routes or races.WIN_ROUTES,
            status=status,
            intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
            attempts=1 if status == "FAILED" else 0,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _pins(res=RES, sw=SW):
    async with TestSessionLocal() as s:
        rows = (
            await s.execute(
                select(RouteAssignment).where(
                    RouteAssignment.reservation_id == res, RouteAssignment.device_id == sw
                )
            )
        ).scalars()
        return [(r.id, r.status, r.intended, r.attempts, r.last_error, r.routes) for r in rows]


async def _live(res=RES, sw=SW):
    return [p for p in await _pins(res, sw) if p[1] != "RELEASED"]


# --- 1. the index ---------------------------------------------------------------------

LIVE = [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")]


@pytest.mark.parametrize("first", LIVE, ids=lambda p: "-".join(p))
@pytest.mark.parametrize("second", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_refuses_a_second_live_pin_of_a_key(first, second):
    await _insert(RES, SW, first[0], intended=first[1])
    with pytest.raises(IntegrityError) as refused:
        await _insert(RES, SW, second[0], intended=second[1])
    assert sqlstate_of(refused.value) == "23505"
    assert len(await _live()) == 1


@pytest.mark.parametrize("live", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_takes_released_pins_beside_a_live_one_and_other_keys(live):
    await _insert(RES, SW, "RELEASED")
    await _insert(RES, SW, live[0], intended=live[1])
    await _insert(RES, SW, "RELEASED")
    for res, sw in ((RES_2, SW), (RES, SW_2)):
        await _insert(res, sw, live[0], intended=live[1])
    assert len(await _pins()) == 3 and len(await _live()) == 1


# --- 2. each insert branch losing its insert to another writer --------------------------


@pytest.mark.parametrize(
    ("loser", "winner"), list(races.RACES), ids=["-loses-to-".join(k) for k in races.RACES]
)
async def test_an_insert_that_loses_to_another_writers_pin_writes_through_its_update_branch(
    loser, winner
):
    neighbors = {
        (res, sw): await _insert(res, sw, "FAILED") for res, sw in ((RES_2, SW), (RES, SW_2))
    }
    before = {key: await _pins(*key) for key in neighbors}
    row, inserts = await races.race(TestSessionLocal, loser, winner, RES, SW)
    live = await _live()
    assert len(live) == 1, live
    assert len(await _pins()) == 1, "nothing was inserted beside the winner"
    assert live[0][1:] == races.RACES[(loser, winner)]
    assert row is not None and row.id == live[0][0]
    # The loser's one insert was refused: its second round wrote on the winner.
    assert inserts == [False]
    assert {key: await _pins(*key) for key in neighbors} == before


async def test_an_insert_refused_on_every_round_raises_and_writes_nothing():
    """Simulated: the index cannot refuse three inserts in a row here, so
    `_insert_live_pin` answers a refusal each time without writing."""
    rounds = []

    async def refused(db, row):
        rounds.append(row)
        return False

    for kind in ("active", "build-failure", "release-failure"):
        rounds.clear()
        with patch.object(route_service, "_insert_live_pin", new=refused):
            async with TestSessionLocal() as s:
                with pytest.raises(LivePinInsertRefused):
                    await races.WRITERS[kind](s, RES, SW, races.LOSE_ROUTES)
        assert len(rounds) == LIVE_PIN_INSERT_ATTEMPTS
    assert await _pins() == []


class _NotNull(Exception):
    sqlite_errorname = "SQLITE_CONSTRAINT_NOTNULL"


async def test_a_refusal_that_is_not_a_unique_violation_is_raised_not_retried():
    """Simulated: the commit raises an integrity refusal with SQLite's NOT NULL code."""
    commits = []

    async def refuse(*_a, **_k):
        commits.append(1)
        raise IntegrityError("INSERT", {}, _NotNull())

    for kind in ("active", "build-failure"):
        commits.clear()
        async with TestSessionLocal() as s:
            with patch.object(s, "commit", new=refuse), pytest.raises(IntegrityError):
                await races.WRITERS[kind](s, RES, SW, races.LOSE_ROUTES)
        assert commits == [1]
    assert await _pins() == []


# --- 4. the settle step of migration 0029 ---------------------------------------------

EMPTY_NEXT_HOP = {"destination": "10.1.0.0/24", "interface": "eth1", "next_hop": ""}
NO_NEXT_HOP = {"destination": "10.1.0.0/24", "interface": "eth1"}


def _upgrade(conn):
    with Operations.context(MigrationContext.configure(conn)):
        fold.migration.upgrade()


def _indexes(conn) -> set[str]:
    return {
        i["name"]
        for i in sa.inspect(conn).get_indexes(RouteAssignment.__tablename__)
        if i["name"].startswith("uq_")
    }


async def test_migration_0029_settles_every_layout_and_runs_twice():
    await restore_pre_2007_index(test_engine)
    async with test_engine.begin() as conn:
        ids = await conn.run_sync(fold.seed)
    async with test_engine.connect() as conn:
        before = await conn.run_sync(fold.read)
    for _ in range(2):
        async with test_engine.begin() as conn:
            await conn.run_sync(_upgrade)
        async with test_engine.connect() as conn:
            after = await conn.run_sync(fold.read)
            indexes = await conn.run_sync(_indexes)
        fold.check(before, after, ids)
        assert indexes == {"uq_route_live_per_res_device"}
    # The index the upgrade built refuses a second live pin of a settled key.
    res, sw = fold.key_of("three-pins")
    with pytest.raises(IntegrityError):
        await _insert(res, sw, "FAILED")


@pytest.mark.parametrize(
    ("routes", "expected"),
    [
        ([[fold.R1], [fold.R1_AGAIN]], [fold.R1]),
        ([[fold.R1], [fold.R1_VRF]], [fold.R1, fold.R1_VRF]),
        ([[fold.R2, fold.R1], [fold.R1, fold.R3]], [fold.R2, fold.R1, fold.R3]),
        ([[], None, "not a list", [fold.ODD, fold.ODD, fold.R1]], [fold.ODD, fold.R1]),
        # An empty next hop is the same identity as none (the shared identity's rule).
        ([[EMPTY_NEXT_HOP], [NO_NEXT_HOP]], [EMPTY_NEXT_HOP]),
    ],
    ids=["canonical-destination", "virtual-router", "order", "odd-entries", "empty-next-hop"],
)
def test_the_settle_steps_union_keeps_each_route_identity_once_in_order(routes, expected):
    assert fold.migration.union_routes(routes) == expected


def test_the_frozen_route_identity_is_the_shared_one():
    """The migration's frozen copy answers as `herd_common`'s for the shapes it meets."""
    from herd_common.l3_route_identity import route_identity_key

    shapes = [
        ("10.1.0.7/24", "eth1", "192.0.2.1", None),
        ("10.1.0.0/24", "eth1", "", "blue"),
        ("not-a-network", "eth2", None, ""),
        (None, None, None, None),
        ("2001:db8::1/64", "eth3", "2001:db8::fe", None),
    ]
    for shape in shapes:
        assert fold.migration.route_identity_key(*shape) == route_identity_key(*shape)


def test_the_wiring_state_model_matches_the_migrations_table():
    assert ReservationWiringState.__tablename__ == fold.migration._wiring_state().name
    assert RouteAssignment.__tablename__ == fold.migration.TABLE
