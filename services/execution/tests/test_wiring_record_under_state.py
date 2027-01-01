"""A record of a build reads the reservation's wiring state first, and a retried release is
checked at its own call. In-memory SQLite, which has no row lock: what is pinned here is what each
writer reads and writes, and in which order. Two sides at once, against Postgres, are in
test_wiring_record_under_state_live_pg.py.
"""

import ast
import inspect
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l1_assignment_service, l2_membership_service, route_service
from app.services.l1_assignment_service import freeze_reservation_wiring, hold_wiring_state
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON
from app.services.route_service import _record_route_active_once
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_retry_service import reattempt_reservation
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._wiring_record_stage import (
    HELD,
    LEDGER,
    NEW,
    OLD,
    PORTS,
    STATE_ROW,
    TWO_ROWS,
    WRITERS,
    Stage,
    a_build_is_recorded_during_the_login,
    held_by_the_writer,
    one_tick_drives_a_build_and_a_release,
    removal,
    seed,
    write,
)
from tests.test_wiring_retry_claim_race_live_pg import (
    SWITCH_ID,
    _between_the_two_reads,
    _session_ctx,
)

pytestmark = pytest.mark.asyncio

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def ledger():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _state(reservation_id) -> tuple | None:
    async with Session() as db:
        row = await db.get(ReservationWiringState, reservation_id)
        return None if row is None else (row.frozen, row.last_applied_fork_version, row.frozen_at)


# --- The wiring state of a record ---------------------------------------------------------


@pytest.mark.parametrize("state_row", STATE_ROW.values(), ids=STATE_ROW.keys())
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_record_reads_the_wiring_state_before_its_ledger(writer, state_row):
    """The first statement of every record reads the state row, and a reservation with none
    gets one before the ledger is read: not frozen, with no version."""
    layer, before = WRITERS[writer]
    reservation_id = uuid.uuid4()
    allocation_id = await seed(Session, reservation_id, layer, before, state_row)
    statements: list[str] = []

    def _note(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _note)
    try:
        async with Session() as db:
            row = await write(db, writer, reservation_id, allocation_id)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _note)
    of_the_state = [s for s in statements[: 1 if state_row else 3] if "_wiring_state" in s]
    assert len(of_the_state) == (1 if state_row else 3), statements[:3]
    assert await _state(reservation_id) == (False, None, None)
    assert row.status == ("FAILED" if "failure" in writer else "ACTIVE")


async def test_the_wiring_state_a_record_inserts_is_the_one_a_freeze_and_a_stamp_write():
    reservation_id = uuid.uuid4()
    async with Session() as db:
        assert await hold_wiring_state(db, reservation_id) is False
        assert await hold_wiring_state(db, str(reservation_id)) is False
        await db.commit()
        await l1_assignment_service.stamp_last_applied(db, reservation_id, 4)
        assert await hold_wiring_state(db, reservation_id) is False
        await freeze_reservation_wiring(db, reservation_id)
        assert await hold_wiring_state(db, reservation_id) is True
        await db.commit()
    frozen, version, frozen_at = await _state(reservation_id)
    assert (frozen, version) == (True, 4)
    assert frozen_at is not None


async def test_the_wiring_state_is_read_from_the_database_not_from_the_session():
    """A session that loaded the state row before the freeze still answers frozen."""
    reservation_id = uuid.uuid4()
    async with Session() as db:
        db.add(ReservationWiringState(reservation_id=reservation_id))
        await db.commit()
        loaded = await db.get(ReservationWiringState, reservation_id)
        await db.execute(
            update(ReservationWiringState)
            .values(frozen=True)
            .execution_options(synchronize_session=False)
        )
        assert loaded.frozen is False
        assert await hold_wiring_state(db, reservation_id) is True


def _functions_that_record_a_build(source: str) -> dict[str, bool]:
    """Every function of a ledger service that writes a row ACTIVE, by a keyword or a dict
    entry named `status`, or that writes a build failure
    (`frozen_build_failure_values`); True when it calls `hold_wiring_state`."""
    found = {}
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.AsyncFunctionDef):
            continue
        records = holds = False
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                called = getattr(node.func, "id", None)
                holds |= called == "hold_wiring_state"
                records |= called == "frozen_build_failure_values"
                records |= any(
                    keyword.arg == "status"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == "ACTIVE"
                    for keyword in node.keywords
                )
            if isinstance(node, ast.Dict):
                records |= any(
                    isinstance(key, ast.Constant)
                    and key.value == "status"
                    and isinstance(value, ast.Constant)
                    and value.value == "ACTIVE"
                    for key, value in zip(node.keys, node.values, strict=True)
                )
        if records:
            found[function.name] = holds
    return found


@pytest.mark.parametrize(
    "service",
    [l1_assignment_service, l2_membership_service, route_service],
    ids=lambda s: s.__name__,
)
async def test_every_function_that_records_a_build_holds_the_wiring_state(service):
    """A new writer of a build has to call `hold_wiring_state` too. The scan sees a status
    written as a keyword or a dict entry with the literal "ACTIVE", in an async function of
    these three modules; a row attribute set to it, or a value built elsewhere, it does not."""
    found = _functions_that_record_a_build(inspect.getsource(service))
    assert len(found) >= 2
    assert all(found.values()), found


async def test_the_scan_names_a_writer_that_does_not_hold_the_wiring_state():
    source = (
        "async def held(db):\n    await hold_wiring_state(db, r)\n    Row(status='ACTIVE')\n"
        "async def by_keyword(db):\n    q.values(status='ACTIVE')\n"
        "async def by_entry(db):\n    v = {'status': 'ACTIVE'}\n"
        "async def by_failure(db):\n    frozen_build_failure_values(m, 1)\n"
        "async def reads(db):\n    q.where(Row.status == 'ACTIVE')\n"
        "async def releases(db):\n    q.values(status='RELEASED')\n"
    )
    assert _functions_that_record_a_build(source) == {
        "held": True,
        "by_keyword": False,
        "by_entry": False,
        "by_failure": False,
    }


# --- A pin recorded on a frozen reservation ----------------------------------------------


async def _freeze(reservation_id) -> None:
    async with Session() as db:
        await freeze_reservation_wiring(db, reservation_id)


@pytest.mark.parametrize(
    "writer", ["l3 provision, failed pin", "l3 provision, held pin", "l3 failure, held pin"]
)
async def test_a_pin_parked_on_a_frozen_reservation_keeps_its_routes_and_gains_the_new(writer):
    layer, before = WRITERS[writer]
    reservation_id = uuid.uuid4()
    await seed(Session, reservation_id, layer, before, True)
    await _freeze(reservation_id)
    async with Session() as db:
        row = await write(db, writer, reservation_id, None)
    assert (row.status, row.intended, row.routes) == ("FAILED", "RELEASED", NEW)


@pytest.mark.parametrize("pin", ["released", "pending release"])
@pytest.mark.parametrize("writer", ["l3 provision, held pin", "l3 failure, held pin"])
async def test_route_calls_recorded_after_their_pin_was_removed_are_a_pending_release(writer, pin):
    """The end of the reservation removed the pin, or its removal failed, while route calls were
    at the switch for longer than their claim. What they may have left is recorded as a pending
    release, beside the released pin or on the pending one, and the next tick removes it."""
    async with Stage(Session) as stage:
        await seed(Session, stage.res, "l3", HELD, True)
        await stage.freeze()
        async with Session() as db:
            row = await db.scalar(
                select(RouteAssignment).where(RouteAssignment.reservation_id == stage.res)
            )
            row.status, row.intended, row.claimed_until = "RELEASED", "RELEASED", None
            if pin == "pending release":
                row.status = "FAILED"
            await db.commit()
            await write(db, writer, stage.res, None)
            left = await db.scalar(
                select(RouteAssignment)
                .where(
                    RouteAssignment.reservation_id == stage.res,
                    RouteAssignment.status != "RELEASED",
                )
                .execution_options(populate_existing=True)
            )
        assert (left.status, left.intended, left.routes) == ("FAILED", "RELEASED", NEW)
        assert (await stage.tick())["released"] == 1
        assert stage.calls == [("remove_route", route["destination"]) for route in NEW]


@pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "not frozen"])
async def test_a_held_provision_failure_whose_pin_was_released_is_a_pending_release(frozen):
    """A retry's provision partly failed at the switch while the pin it holds was released. On
    a frozen reservation the routes it drove are recorded as a pending release, which the
    next tick removes; on any other nothing is recorded."""
    async with Stage(Session) as stage:
        await seed(Session, stage.res, "l3", HELD, True)
        async with Session() as db:
            await route_service.release_route_membership(db, stage.res, SWITCH_ID)
        if frozen:
            await stage.freeze()
        async with Session() as db:
            written = await route_service.record_route_failed(
                db,
                stage.res,
                SWITCH_ID,
                NEW,
                1,
                "driver timeout",
                intended="ACTIVE",
                holder_or_unclaimed=True,
                **held_by_the_writer(stage.res),
            )
        assert written is None
        assert (await stage.tick())["released"] == (1 if frozen else 0)
        assert stage.calls == ([("remove_route", r["destination"]) for r in NEW] if frozen else [])


@pytest.mark.parametrize("frozen", [True, False])
async def test_a_delta_that_was_not_started_records_nothing_without_an_active_pin(frozen):
    reservation_id = uuid.uuid4()
    await seed(Session, reservation_id, "l3", None, True)
    if frozen:
        await _freeze(reservation_id)
    async with Session() as db:
        answer = await route_service.record_route_reconcile_failed(
            db, reservation_id, SWITCH_ID, 1, "timeout", OLD
        )
        assert answer is None and not db.in_transaction()
        assert (await db.scalars(select(RouteAssignment))).all() == []


@pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "not frozen"])
@pytest.mark.parametrize("routes", [OLD, NEW], ids=["recorded already", "one more route"])
async def test_a_later_round_of_a_provision_over_an_active_pin(frozen, routes):
    """A provision whose insert was refused reads the pin that was recorded first. On a frozen
    reservation a pin that misses a route of the provision becomes a pending release with it;
    otherwise the pin stays ACTIVE and holds the routes of both."""
    reservation_id = uuid.uuid4()
    await seed(Session, reservation_id, "l3", "ACTIVE", True)
    if frozen:
        await _freeze(reservation_id)
    async with Session() as db:
        await _record_route_active_once(db, reservation_id, SWITCH_ID, routes, lost_race=True)
        pin = (await db.scalars(select(RouteAssignment))).one()
    parked = frozen and routes is NEW
    assert (pin.status, pin.intended) == (("FAILED", "RELEASED") if parked else ("ACTIVE",) * 2)
    assert pin.routes == routes


@pytest.mark.parametrize("case", ["l1, pinned reason", "l2, pinned reason", "l2, no allocation"])
async def test_a_held_failure_with_nothing_a_removal_could_name_is_recorded_as_it_is(case):
    """A build failure of a row the pass holds, on a frozen reservation, with a reason no retry
    drives or with no allocation: it stays a failed build, as one written by key does."""
    layer = case[:2]
    reservation_id = uuid.uuid4()
    allocation_id = await seed(Session, reservation_id, layer, HELD, True)
    await _freeze(reservation_id)
    reason = f"{WIRING_UNRESOLVABLE_REASON}: x" if "pinned" in case else "driver timeout"
    if "no allocation" in case:
        allocation_id = None
        async with Session() as db:
            await db.execute(update(LEDGER[layer]).values(vlan_assignment_id=uuid.UUID(int=0)))
            await db.commit()
    held = held_by_the_writer(reservation_id)
    async with Session() as db:
        if layer == "l1":
            row = await l1_assignment_service.record_l1_failed(
                db, reservation_id, SWITCH_ID, *PORTS, 1, reason, intended="ACTIVE", **held
            )
        else:
            row = await l2_membership_service.record_l2_failed(
                db,
                reservation_id,
                allocation_id,
                SWITCH_ID,
                PORTS[0],
                1,
                reason,
                intended="ACTIVE",
                **held,
            )
        await db.refresh(row)
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", reason)
    assert row.claimed_until is None


@pytest.mark.parametrize("names", ["no allocation", "one another row of the port is on"])
async def test_a_held_failure_that_keeps_its_rows_allocation_is_a_pending_release(names):
    """An L2 build failure of a row the pass holds, on a frozen reservation, that names no
    allocation, or one the index refuses the row: the row keeps its own allocation, whose
    number a removal can name, and is a pending release, as one written by key is."""
    reservation_id, sibling = uuid.uuid4(), uuid.uuid4()
    own = await seed(Session, reservation_id, "l2", HELD, True)
    named = None if names == "no allocation" else sibling
    if named is not None:
        async with Session() as db:
            db.add(
                LEDGER["l2"](
                    reservation_id=reservation_id,
                    vlan_assignment_id=sibling,
                    switch_device_id=SWITCH_ID,
                    port=PORTS[0],
                    status="FAILED",
                    intended="RELEASED",
                    attempts=0,
                )
            )
            await db.execute(update(VlanAssignment).values(status="RELEASED"))
            await db.commit()
    await _freeze(reservation_id)
    async with Session() as db:
        row = await l2_membership_service.record_l2_failed(
            db,
            reservation_id,
            named,
            SWITCH_ID,
            PORTS[0],
            1,
            "driver timeout",
            intended="ACTIVE",
            **held_by_the_writer(reservation_id),
        )
        await db.refresh(row)
    assert (row.status, row.intended, row.attempts) == ("FAILED", "RELEASED", 0)
    assert (row.vlan_assignment_id, row.claimed_until) == (own, None)


# --- The end of a reservation -------------------------------------------------------------

_RECORDED = {"l1": "l1 connect, new row", "l2": "l2 join, new row", "l3": "l3 provision, new pin"}


@pytest.mark.parametrize("layer", _RECORDED)
async def test_a_row_recorded_active_between_the_two_reads_of_the_teardown_is_removed(layer):
    """The teardown reads its FAILED rows, then its ACTIVE ones. The row is FAILED at the first
    read and ACTIVE at the second, so it is in both lists, and it is removed once."""
    async with Stage(Session) as stage:
        await seed(Session, stage.res, layer, "FAILED", True)
        model = LEDGER[layer]

        async def _record():
            values = {"status": "ACTIVE", **({"routes": NEW} if layer == "l3" else {})}
            async with Session() as db:
                await db.execute(
                    update(model).where(model.reservation_id == stage.res).values(**values)
                )
                await db.commit()

        reads, state = _between_the_two_reads(layer, _record)
        await stage.freeze()
        for p in reads:
            p.start()
        try:
            await stage.teardown()
        finally:
            for p in reversed(reads):
                p.stop()
        assert state["reads"] == 2
        assert stage.calls == removal(_RECORDED[layer])
        assert await stage.rows(layer) == [("RELEASED", "RELEASED")]


# --- A retried release is checked at its own call (WIRE-LEDGER-16) ------------------------


@pytest.mark.parametrize("first", ["build", "release"])
@pytest.mark.parametrize("rows", TWO_ROWS)
async def test_a_release_in_a_batch_is_checked_at_its_own_call(rows, first):
    layer, number = TWO_ROWS[rows]
    await one_tick_drives_a_build_and_a_release(Session, layer, first, number)


@pytest.mark.parametrize("channel", ["tick", "manual", "redrive"])
@pytest.mark.parametrize("recorded", [True, False], ids=["a build on the port", "no build"])
@pytest.mark.parametrize("rows", TWO_ROWS)
async def test_a_retried_release_is_checked_after_the_switch_login(rows, recorded, channel):
    layer, number = TWO_ROWS[rows]
    await a_build_is_recorded_during_the_login(Session, layer, recorded, channel, number=number)


async def test_a_release_whose_row_moved_to_another_allocation_is_left_to_a_later_pass():
    await a_build_is_recorded_during_the_login(Session, "l2", True, "manual", moved=True)


@pytest.mark.parametrize("beside_a_build", [True, False], ids=["a build on the port", "no build"])
async def test_a_release_whose_claim_another_pass_took_over_is_left_to_it(beside_a_build):
    """The row carries another pass's claim by the time the release is checked: nothing is
    driven and nothing is written, also when the port rule would settle it, and the row reads
    as in progress."""
    holder = uuid.uuid4()
    async with Stage(Session, meets=holder) as stage:
        await seed(Session, stage.res, "l1", "FAILED", True)
        async with Session() as db:
            await db.execute(
                update(L1ConnectionAssignment)
                .where(L1ConnectionAssignment.reservation_id == stage.res)
                .values(intended="RELEASED")
            )
            await db.commit()
        theirs = datetime.now(timezone.utc) + timedelta(hours=1)
        real = WiringRowClaims.claim

        async def _claim_then_lose_it(self, db, model, row_id, **kwargs):
            taken = await real(self, db, model, row_id, **kwargs)
            async with Session() as other:
                await other.execute(
                    update(model).where(model.id == row_id).values(claimed_until=theirs)
                )
                await other.commit()
                if beside_a_build:
                    await l1_assignment_service.record_l1_connect(
                        other, holder, SWITCH_ID, PORTS[0], "0/0/29"
                    )
            return taken

        with patch.object(WiringRowClaims, "claim", new=_claim_then_lose_it):
            done = await reattempt_reservation(
                stage.res, _session_ctx(Session), reader=stage.reader
            )
        assert [result["outcome"] for result in done["results"]] == ["in_progress"]
        assert stage.calls == []
        assert await stage.rows("l1") == [("FAILED", "RELEASED")]
