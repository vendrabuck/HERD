"""A row a pass parks and then removes itself is held until that removal (issue #1823).

The wiring_changed reconcile settles a stale FAILED build (WIRE-STALE-1 to 3) and the
terminal teardown a FAILED build (WIRE-TEARDOWN-6) the same way: the row is parked
FAILED intended RELEASED with attempts 0, the shape the retry tick selects and a claim
admits, and the pass then drives its removal with no claim. The invariant these tests
enumerate: a row parked by such a pass is never selected or claimed by another pass
until that pass's removal of it is recorded (released, or failed and handed to the
retry channels), or the pass has ended (its holds are cleared at once), or the process
died and the hold expired.

The space: {L1, L2, L3} times {the reconcile's park, the teardown's park} times {the
tick's due select, `WiringRowClaims.claim` and the manual retry, a second pass's park}
times {the pass reaches the row, the pass ends or dies after the park, the pass spends
longer than one row's budget on the removals ahead of the row}. Every case seeds an
ACTIVE row whose removal the pass drives BEFORE the parked row's (on the same switch on
L1 and L2, on another switch on L3), so "ahead of the row" is a real driver call.

  - The reconcile parks each stale row at its own step (after the removals ahead of
    it), held for one row's budget, so a slow pass ahead of the row cannot outlast it.
  - The teardown parks a layer's rows before the layer's first driver call (a dying
    pass must leave them in a shape the retry channels finish on a frozen
    reservation), held for one switch's walk (`switch_walk_budget`), and renews the
    holds of the rows it has not reached at the start of every switch
    (`ParkHolds.renew`), so a dead pass leaves them held one switch's walk, not the
    layer's.

In-memory SQLite; the Postgres staging is in tests/test_wiring_retry_claim_race_live_pg.py.
"""

import asyncio
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.l1_assignment_service import TEARDOWN_PENDING_DISCONNECT
from app.services.l2_membership_service import TEARDOWN_PENDING_VLAN_REMOVAL
from app.services.nats_consumer import (
    WIRING_STALE_BUILD_REASON,
    _teardown_from_ledgers,
    handle_wiring_changed,
)
from app.services.route_service import TEARDOWN_PENDING_REMOVAL
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_budget,
    switch_walk_budget,
)
from sqlalchemy import select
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


RES = uuid.uuid4()
# Another reservation with a due release row of its own: a select that answers nothing
# at all cannot pass for one that leaves out only the held row.
FOREIGN = uuid.uuid4()
SWITCH = {"l1": uuid.uuid4(), "l2": uuid.uuid4(), "l3": uuid.uuid4()}
# L3: the switch whose ACTIVE pin is deprovisioned before the parked pin's switch.
L3_AHEAD = uuid.uuid4()
CONNECTION_TYPE = {"l1": "Layer 1 Switch", "l2": "Layer 2 Switch", "l3": "Layer 3 Switch"}
MODEL = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment, "l3": RouteAssignment}
RELEASE_ACTION = {"l1": "disconnect_ports", "l2": "remove_from_vlan", "l3": "remove_route"}
# The parked row's key, and the key of the ACTIVE row removed ahead of it.
ROW_PAIR, AHEAD_PAIR = ("0/0/3", "0/0/4"), ("0/0/1", "0/0/2")
ROW_PORT, AHEAD_PORT = "0/0/9", "0/0/8"
ROW_ROUTE = {"destination": "10.9.0.0/24", "next_hop": "10.9.0.1"}
AHEAD_ROUTE = {"destination": "10.8.0.0/24", "next_hop": "10.8.0.1"}
VLAN = 100
FABRIC = uuid.uuid4()
SUCCESS = {"success": True, "output": {}, "error": None, "duration_ms": 1}
TEMPLATE = {"id": "t", "name": "t", "sections": []}
DRIVER_ID = str(uuid.uuid4())
TEARDOWN_REASON = {
    "l1": TEARDOWN_PENDING_DISCONNECT,
    "l2": TEARDOWN_PENDING_VLAN_REMOVAL,
    "l3": TEARDOWN_PENDING_REMOVAL,
}
LAYERS = ["l1", "l2", "l3"]


# The teardown's walk (issue #1823): three switches per layer, one parked row on each.
WALK = {layer: [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()] for layer in LAYERS}


def _layer_of(device_id) -> str | None:
    for layer, switch in SWITCH.items():
        if str(device_id) == str(switch):
            return layer
    for layer, switches in WALK.items():
        if str(device_id) in {str(switch) for switch in switches}:
            return layer
    return "l3" if str(device_id) == str(L3_AHEAD) else None


async def _device(device_id, client=None):
    layer = _layer_of(device_id)
    if layer is None:
        return None
    return {
        "id": str(device_id),
        "name": layer,
        "template_id": "t",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha",
        "driver_filename": "d.zip",
        "connection_type": CONNECTION_TYPE[layer],
        "field_data": {},
    }


def _reader() -> StubUpstreamReader:
    """Switch and template reads for every switch; the fork intends nothing, so every
    recorded row of the reservation is due for removal and every FAILED build is
    stale."""
    return StubUpstreamReader(devices=_device, templates=always(TEMPLATE), fork_intents=always([]))


def _base_patches(stack: ExitStack) -> None:
    for p in (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d")),
        patch("app.services.driver_sandbox.execute_driver_method", return_value=SUCCESS),
        # The L2 reconcile refreshes its allocations' scopes through cabling's fabric
        # lookup; one fabric for every switch.
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ):
        stack.enter_context(p)


async def _allocation(reservation=RES) -> uuid.UUID:
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=reservation,
            fabric_id=uuid.uuid4(),
            vlan_id=VLAN,
            switch_device_ids=[str(SWITCH["l2"])],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        return va.id


async def _seed(layer: str, *, ahead: bool, reservation=RES, intended="ACTIVE", status=None):
    """The parked row (`ahead` False: FAILED intended ACTIVE, attempts 3, a retryable
    reason) or the ACTIVE row removed ahead of it (`ahead` True)."""
    common = {
        "reservation_id": reservation,
        "status": status or ("ACTIVE" if ahead else "FAILED"),
        "intended": "ACTIVE" if ahead else intended,
        "attempts": 0 if ahead else 3,
        "last_error": None if ahead else "driver timeout",
    }
    if layer == "l1":
        port_a, port_b = AHEAD_PAIR if ahead else ROW_PAIR
        row = L1ConnectionAssignment(
            switch_device_id=SWITCH["l1"], port_a=port_a, port_b=port_b, **common
        )
    elif layer == "l2":
        async with TestSessionLocal() as s:
            existing = (
                await s.execute(
                    select(VlanAssignment.id).where(VlanAssignment.reservation_id == reservation)
                )
            ).scalar()
        alloc = existing or await _allocation(reservation)
        row = L2PortAssignment(
            switch_device_id=SWITCH["l2"],
            port=AHEAD_PORT if ahead else ROW_PORT,
            vlan_assignment_id=alloc,
            **common,
        )
    else:
        row = RouteAssignment(
            device_id=L3_AHEAD if ahead else SWITCH["l3"],
            routes=[AHEAD_ROUTE if ahead else ROW_ROUTE],
            **common,
        )
    async with TestSessionLocal() as s:
        s.add(row)
        await s.commit()
        return row.id


def _utc(stamp):
    if stamp is not None and stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp


async def _row(layer: str, row_id) -> tuple:
    async with TestSessionLocal() as s:
        row = await s.get(MODEL[layer], row_id)
        return (row.status, row.intended, row.attempts, row.last_error)


async def _stamp(layer: str, row_id):
    async with TestSessionLocal() as s:
        return _utc((await s.get(MODEL[layer], row_id)).claimed_until)


async def _due_ids(layer: str, now=None) -> set:
    """The ids the retry tick's real due select of `layer` answers (cap 10)."""
    from app.services.l1_assignment_service import due_failed_rows
    from app.services.l2_membership_service import due_failed_l2_rows
    from app.services.route_service import due_failed_route_rows

    due = {"l1": due_failed_rows, "l2": due_failed_l2_rows, "l3": due_failed_route_rows}[layer]
    async with TestSessionLocal() as s:
        ids = {r.id for r in await due(s, 1000, 10, now)}
        await s.rollback()
    return ids


async def _claim(layer: str, row_id) -> tuple[bool, bool]:
    claims = WiringRowClaims()
    async with TestSessionLocal() as s:
        claimed = await claims.claim(s, MODEL[layer], row_id, intended="RELEASED")
    return claimed, row_id in claims.lost


async def _manual_retry() -> dict:
    from app.services.wiring_retry_service import reattempt_reservation

    result = await reattempt_reservation(RES, _db_session_factory(), reader=_reader())
    return {r["id"]: r["outcome"] for r in result["results"]}


async def _tick() -> dict:
    from app.services.wiring_retry_service import run_wiring_retry_tick

    return await run_wiring_retry_tick(_db_session_factory(), reader=_reader())


async def _freeze(reservation=RES) -> None:
    from app.services.l1_assignment_service import freeze_reservation_wiring

    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, reservation)


def _is_row_call(layer: str, action: str, method_kwargs) -> bool:
    """The parked row's own removal call (the ACTIVE row ahead of it has other ports,
    another route)."""
    if action != RELEASE_ACTION[layer]:
        return False
    kwargs = method_kwargs or {}
    if layer == "l1":
        return {kwargs.get("port_a"), kwargs.get("port_b")} == set(ROW_PAIR)
    if layer == "l2":
        return kwargs.get("port") == ROW_PORT
    return kwargs.get("destination") == ROW_ROUTE["destination"]


async def _run_pass(pass_name: str, on_call) -> None:
    """Run the reconcile (a full reconcile to an intent that names nothing) or the
    terminal teardown of RES, with `_run_driver_with_retry` answered by `on_call`
    (awaited with the action and the method kwargs before the call succeeds)."""

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
        step=None,
    ):
        await on_call(action, method_kwargs)
        return True, 1, None, SUCCESS

    with ExitStack() as stack:
        _base_patches(stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        if pass_name == "reconcile":
            await handle_wiring_changed(
                {"reservation_id": str(RES), "fork_version": 1},
                _db_session_factory(),
                reader=_reader(),
            )
        else:
            await _teardown_from_ledgers(str(RES), _reader(), _db_session_factory())


def _row_budget(layer: str) -> timedelta:
    """The reconcile's hold: one row's claim budget."""
    return claim_budget()


def _walk_budget(layer: str) -> timedelta:
    """The teardown's hold of the seeded parked row at its own switch: on L1 and L2 one
    switch's walk, the ACTIVE row and the parked row on one switch (a login, two
    removals, a logout); on L3 one row's claim budget, whatever the switch's routes."""
    return claim_budget() if layer == "l3" else switch_walk_budget(2 + 2)


def _parked(pass_name: str, layer: str) -> tuple:
    reason = WIRING_STALE_BUILD_REASON if pass_name == "reconcile" else TEARDOWN_REASON[layer]
    return ("FAILED", "RELEASED", 0, reason)


async def _seed_case(pass_name: str, layer: str):
    """The parked row and the ACTIVE row ahead of it; the reservation frozen for the
    teardown. Answers the parked row's id."""
    await _seed(layer, ahead=True)
    row_id = await _seed(layer, ahead=False)
    if pass_name == "teardown":
        await _freeze()
    return row_id


# --- The pass reaches the row: the tick, a claim, the manual retry --------------------


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("pass_name", ["reconcile", "teardown"])
async def test_a_row_a_pass_parked_is_held_through_its_own_removal(pass_name, layer):
    """Inside the parked row's own removal driver call, after the removal of the ACTIVE
    row ahead of it: the row is parked, the tick's due select leaves it out (while it
    answers another reservation's due release row), a claim of it is lost, and the
    manual retry reports it `in_progress` with no driver call. The hold is the
    reconcile's one row budget, starting at the row's own step (after the removal ahead
    of it returned), or the teardown's one switch walk, renewed at the start of the
    row's switch (after the pass started, before the row's first driver call). The
    removal's release then clears the stamp."""
    foreign = await _seed(layer, ahead=False, reservation=FOREIGN, intended="RELEASED")
    row_id = await _seed_case(pass_name, layer)
    started = datetime.now(timezone.utc)
    observed: dict = {}

    async def on_call(action, method_kwargs):
        observed.setdefault("first_call", datetime.now(timezone.utc))
        if _is_row_call(layer, action, method_kwargs):
            observed["now"] = datetime.now(timezone.utc)
            observed["row"] = await _row(layer, row_id)
            observed["stamp"] = await _stamp(layer, row_id)
            observed["due"] = await _due_ids(layer)
            observed["claim"] = await _claim(layer, row_id)
            observed["manual"] = await _manual_retry()
        elif action == RELEASE_ACTION[layer]:
            observed["ahead_done"] = datetime.now(timezone.utc)

    await _run_pass(pass_name, on_call)

    assert observed["row"] == _parked(pass_name, layer)
    assert foreign in observed["due"], "the select answers a due release row"
    assert row_id not in observed["due"], "the tick does not select the held row"
    assert observed["claim"] == (False, True)
    assert observed["manual"][str(row_id)] == "in_progress"
    now, stamp = observed["now"], observed["stamp"]
    assert stamp is not None and stamp > now
    if pass_name == "reconcile":
        assert observed["ahead_done"] + _row_budget(layer) <= stamp <= now + _row_budget(layer)
    else:
        walk = _walk_budget(layer)
        assert started + walk <= stamp <= now + walk
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")
    assert await _stamp(layer, row_id) is None, "the release clears the hold"


# --- The pass spends longer than one row's budget ahead of the row --------------------


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_reconcile_parks_a_stale_row_only_at_its_own_step(layer):
    """Inside the driver call of the removal AHEAD of the stale row, the row is not
    parked yet (FAILED intended ACTIVE, its attempts and reason, no stamp): whatever
    the time the pass spends on the removals ahead of it, the hold the row gets starts
    at its own step and lasts one row's budget from there. Before #1823 the row was
    parked at the start of the pass (and before #1814 not held at all)."""
    row_id = await _seed_case("reconcile", layer)
    observed: dict = {}

    async def on_call(action, method_kwargs):
        if action == RELEASE_ACTION[layer] and not _is_row_call(layer, action, method_kwargs):
            observed["row"] = await _row(layer, row_id)
            observed["stamp"] = await _stamp(layer, row_id)

    await _run_pass("reconcile", on_call)
    assert observed["row"] == ("FAILED", "ACTIVE", 3, "driver timeout")
    assert observed["stamp"] is None
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_the_teardowns_hold_outlasts_one_row_budget_of_removals_ahead(layer):
    """The teardown parks before the layer's first driver call, so a row reached last
    must stay held for everything the layer drives ahead of it. At the instant a hold
    of one row's budget would have lapsed (one row budget and a second after the row's
    own call began), the due select still leaves the row out. (Hours of switches ahead
    of the row, beyond a hold written once, are the renewal tests below; an L3 pin is held for
    one row's budget and renewed between the calls.)"""
    row_id = await _seed_case("teardown", layer)
    observed: dict = {}

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            now = datetime.now(timezone.utc)
            observed["stamp"] = await _stamp(layer, row_id)
            observed["due_after_one_budget"] = await _due_ids(
                layer, now=now + claim_budget() + timedelta(seconds=1)
            )

    await _run_pass("teardown", on_call)
    assert observed["stamp"] is not None
    assert row_id not in observed["due_after_one_budget"]
    assert _walk_budget(layer) > claim_budget() + timedelta(minutes=1)
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_tick_ahead_of_the_reconciles_step_leaves_one_removal(layer):
    """A tick that runs while the reconcile drives the removal ahead of the stale row
    finds the row still a build (it is not parked yet), revalidates its intent, finds
    it gone, and parks it for the release channels without driving it (WIRE-RETRY,
    issue #491). The reconcile then reaches the row: on L1 and L2 its park holds the
    row as it is (direction, attempts, and reason kept) and removes it; on L3 its park
    leaves a pin already intended RELEASED to the retry channels, and the next tick
    removes it. Either way the row's removal reaches the driver exactly once."""
    row_id = await _seed_case("reconcile", layer)
    row_calls: list[str] = []
    observed: dict = {}

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            row_calls.append("reconcile")
        elif action == RELEASE_ACTION[layer] and "tick" not in observed:
            observed["tick"] = await _tick()
            observed["after_tick"] = await _row(layer, row_id)

    def _counting(driver_path, action, context, **kwargs):
        if _is_row_call(layer, action, kwargs.get("method_kwargs")):
            row_calls.append("tick")
        return SUCCESS

    await _run_pass("reconcile", on_call)
    assert observed["after_tick"] == ("FAILED", "RELEASED", 0, WIRING_STALE_BUILD_REASON)
    if layer == "l3":
        assert (await _row(layer, row_id))[:2] == ("FAILED", "RELEASED")
        assert await _stamp(layer, row_id) is None
    with ExitStack() as stack:
        _base_patches(stack)
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=_counting)
        )
        await _tick()

    assert row_calls == (["tick"] if layer == "l3" else ["reconcile"])
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


# --- A second pass's park --------------------------------------------------------------


async def _sibling_park(layer: str, row_id):
    """Another pass (a second reconcile on another replica, or a second teardown) parks
    and holds the row, through the same park and a ledger of its own."""
    from app.services.l1_assignment_service import park_stale_l1_build
    from app.services.l2_membership_service import park_stale_l2_build
    from app.services.route_service import park_stale_route_build

    park = {"l1": park_stale_l1_build, "l2": park_stale_l2_build, "l3": park_stale_route_build}
    holds = ParkHolds()
    async with TestSessionLocal() as s:
        await park[layer](s, row_id, "the other pass", hold=holds)
    return holds


READER = {
    "l1": ("app.services.l1_assignment_service", "failed_assignments_for_reservation"),
    "l2": ("app.services.l2_membership_service", "failed_memberships_for_reservation"),
    "l3": ("app.services.route_service", "failed_route_assignments_for_reservation"),
}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("pass_name", ["reconcile", "teardown"])
async def test_a_pass_whose_read_another_pass_then_parked_drives_nothing_for_it(pass_name, layer):
    """This pass reads the row FAILED intended ACTIVE, and right after that read
    another pass parks and holds it. This pass then reaches the row: its park finds
    the row intended RELEASED under the other pass's live hold and answers None (the
    teardown's L1 and L2 parks, inside `write_guard`, are refused before it), so this
    pass makes no driver call for the row, and the other pass's hold, attempts, and
    reason stay. The ACTIVE row ahead is still removed."""
    import importlib

    row_id = await _seed_case(pass_name, layer)
    module_name, reader_name = READER[layer]
    module = importlib.import_module(module_name)
    real_read = getattr(module, reader_name)
    sibling: dict = {}

    async def _read_then_sibling_parks(db, reservation_id):
        rows = await real_read(db, reservation_id)
        if "holds" not in sibling and any(r.id == row_id for r in rows):
            sibling["holds"] = await _sibling_park(layer, row_id)
            sibling["stamp"] = await _stamp(layer, row_id)
        return rows

    calls: list[str] = []

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            calls.append("row")
        elif action == RELEASE_ACTION[layer]:
            calls.append("ahead")

    with patch.object(module, reader_name, new=_read_then_sibling_parks):
        await _run_pass(pass_name, on_call)
    assert calls == ["ahead"]
    assert await _row(layer, row_id) == ("FAILED", "RELEASED", 0, "the other pass")
    assert sibling["stamp"] is not None
    assert await _stamp(layer, row_id) == sibling["stamp"]


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("hold_given", [True, False], ids=["a_holding_pass", "a_retry_pass"])
async def test_a_park_of_a_row_another_pass_is_removing(layer, hold_given):
    """The park over a FAILED row already intended RELEASED under another pass's live
    claim (a retry pass, or a pass that holds it for its own removal). A park with
    `hold` (the reconcile's and the teardown's) answers None and writes nothing, on
    every layer: that pass is driving the same removal. On L2 a park without `hold` answers
    the same. On L1 and L3 one (the retry channels' stale park, always inside `write_guard`,
    which refuses such a row first) keeps its behavior from before #1823."""
    from app.services.l1_assignment_service import park_stale_l1_build
    from app.services.l2_membership_service import park_stale_l2_build
    from app.services.route_service import park_stale_route_build

    live = datetime.now(timezone.utc) + timedelta(minutes=3)
    row_id = await _seed(layer, ahead=False, intended="RELEASED")
    async with TestSessionLocal() as s:
        (await s.get(MODEL[layer], row_id)).claimed_until = live
        await s.commit()
    before = await _row(layer, row_id)
    park = {"l1": park_stale_l1_build, "l2": park_stale_l2_build, "l3": park_stale_route_build}
    holds = ParkHolds() if hold_given else None
    async with TestSessionLocal() as s:
        parked = await park[layer](s, row_id, "parked", hold=holds)
    if hold_given or layer == "l2":
        assert parked is None
        assert holds is None or (holds.held, holds.opposed) == ([], set())
        assert await _row(layer, row_id) == before
        assert await _stamp(layer, row_id) == live
    else:
        # The L1 and L3 parks re-park any FAILED row and drop the claim (#817).
        assert parked is not None and parked.id == row_id
        assert await _row(layer, row_id) == ("FAILED", "RELEASED", 0, "parked")
        assert await _stamp(layer, row_id) is None


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_holding_park_over_an_unclaimed_release_row_keeps_its_values(layer):
    """A FAILED row another writer moved into the release direction since the pass
    read it (here the retry's stale park, or a failed release), unclaimed: the park
    with `hold` keeps its direction, attempts, and reason and holds it, so the pass
    removes it with no other pass able to take it meanwhile."""
    from app.services.l1_assignment_service import park_stale_l1_build
    from app.services.l2_membership_service import park_stale_l2_build

    row_id = await _seed(layer, ahead=False, intended="RELEASED")
    before = await _row(layer, row_id)
    park = {"l1": park_stale_l1_build, "l2": park_stale_l2_build}[layer]
    holds = ParkHolds()
    moment = datetime.now(timezone.utc)
    async with TestSessionLocal() as s:
        parked = await park(s, row_id, "parked", hold=holds)
    assert parked is not None and parked.id == row_id
    assert await _row(layer, row_id) == before
    stamp = await _stamp(layer, row_id)
    assert stamp is not None and stamp >= moment + claim_budget()
    assert holds.held == [(MODEL[layer], row_id, stamp)]
    assert row_id not in await _due_ids(layer)


# --- The pass ends, or dies, after the park --------------------------------------------


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_reconcile_that_raised_inside_the_removal_leaves_the_row_due_at_once(layer):
    """The reconcile parks the row at its own step and its removal's driver call
    raises (the message is nacked). No removal recorded anything for the row; the
    reconcile clears the hold it wrote on its way out, so the row is parked, unclaimed,
    and due for the very next tick, which removes it."""
    row_id = await _seed_case("reconcile", layer)

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            raise RuntimeError("worker lost")

    with pytest.raises(RuntimeError):
        await _run_pass("reconcile", on_call)
    assert await _row(layer, row_id) == _parked("reconcile", layer)
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)

    with ExitStack() as stack:
        _base_patches(stack)
        stats = await _tick()
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_reconcile_hold_nobody_cleared_expires_after_one_row_budget(layer):
    """A process that dies after the park runs no clear: simulated by a clear that
    does nothing. The stamp is one row's budget after the park, which happened at the
    row's own step; the due select leaves the row out until the stamp and answers it
    from the stamp on."""
    row_id = await _seed_case("reconcile", layer)
    observed: dict = {}

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            observed["now"] = datetime.now(timezone.utc)
            raise RuntimeError("worker lost")

    with patch.object(ParkHolds, "clear", new=AsyncMock(return_value=0)):
        with pytest.raises(RuntimeError):
            await _run_pass("reconcile", on_call)
    stamp = await _stamp(layer, row_id)
    assert stamp is not None and stamp <= observed["now"] + _row_budget(layer)
    assert row_id not in await _due_ids(layer)
    assert row_id not in await _due_ids(layer, now=stamp - timedelta(microseconds=1))
    assert row_id in await _due_ids(layer, now=stamp)


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_failed_reconcile_removal_clears_the_hold_for_the_next_tick(layer):
    """The reconcile's removal of the parked row fails: its failure write by key
    clears the hold, so the row is FAILED intended RELEASED and due for the next tick
    (WIRE-STALE-4), not after a whole budget."""
    row_id = await _seed_case("reconcile", layer)

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
        step=None,
    ):
        if _is_row_call(layer, action, method_kwargs):
            return False, 3, "boom", None
        return True, 1, None, SUCCESS

    with ExitStack() as stack:
        _base_patches(stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await handle_wiring_changed(
            {"reservation_id": str(RES), "fork_version": 1},
            _db_session_factory(),
            reader=_reader(),
        )
    assert (await _row(layer, row_id))[:2] == ("FAILED", "RELEASED")
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_reconcile_that_raised_ahead_of_the_row_leaves_it_unparked(layer):
    """The reconcile raises while it drives the removal AHEAD of the stale row (the
    message is nacked and redelivered). The row was never reached, so it was never
    parked or held: FAILED intended ACTIVE with its attempts, reason, and no stamp, a
    stale build the redelivered reconcile, or a retry's intent revalidation, settles.
    Before #1823 it was parked at the start of the pass and due at once."""
    row_id = await _seed_case("reconcile", layer)

    async def on_call(action, method_kwargs):
        if action == RELEASE_ACTION[layer] and not _is_row_call(layer, action, method_kwargs):
            raise RuntimeError("worker lost")

    with pytest.raises(RuntimeError):
        await _run_pass("reconcile", on_call)
    assert await _row(layer, row_id) == ("FAILED", "ACTIVE", 3, "driver timeout")
    assert await _stamp(layer, row_id) is None


# --- The switch walk budget -----------------------------------------------------------


def test_the_switch_walk_budget_at_the_defaults():
    """At the defaults (a 30 s driver timeout, no pip install) one action's worst case
    is 90.6 s plus the one-second allowance, and one switch's preparation is two
    20 s reads, the 120 s download deadline, and one action: 251.6 s. One switch with
    one row (three actions) and two preparations is then 778.0 s, 13 minutes; a
    teardown hold of one row's budget (five minutes) would lapse inside that walk. The
    worked figures of section 13: a switch of 50 rows (52 actions) is 5,266.4 s, 88
    minutes, and an L3 pin of 1,000 routes (1,002 actions) 92,286.4 s, 1,539 minutes,
    where a hold of the whole layer (before #1823's renewal) left ten such switches
    held about 14 hours and ten such pins about 10.7 days."""
    from app.services.wiring_claim import switch_preparation_ms

    assert switch_preparation_ms() == 251_600
    assert claim_budget() == timedelta(minutes=5)
    assert switch_walk_budget(3) == timedelta(minutes=13)
    assert switch_walk_budget(52) == timedelta(minutes=88)
    assert switch_walk_budget(1002) == timedelta(minutes=1539)


@pytest.mark.parametrize("actions", [0, 1, 3, 4, 5, 12, 52, 102, 1002])
def test_the_switch_walk_budget_covers_the_switch_and_never_less_than_a_row(actions):
    """The budget is strictly after the summed worst case of one switch's walk (every
    action at its worst case with the allowance, and two switch preparations), by at
    most one minute, never shorter than one row's budget, and grows with the actions."""
    from app.services.wiring_claim import (
        L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS,
        _worst_case_ms,
        switch_preparation_ms,
    )

    walk_ms = (
        _worst_case_ms(actions, L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS)
        + 2 * switch_preparation_ms()
    )
    budget = switch_walk_budget(actions)
    assert budget > timedelta(milliseconds=walk_ms)
    assert budget <= timedelta(milliseconds=walk_ms) + timedelta(minutes=1)
    assert budget >= claim_budget()
    assert switch_walk_budget(actions + 1) >= budget


async def test_a_declined_l2_park_does_not_bring_its_allocation_into_the_pass_check():
    """The reconcile's park of a stale join on an allocation of its own is declined
    (another pass parked and holds the row right after this pass read it). The row is
    left to that pass, so its allocation is not checked for release by this pass's
    apply: it stays ACTIVE (the reservation-wide check that follows leaves it too,
    since a FAILED membership still names it), and no delete_vlan is driven."""
    from app.services import l2_membership_service

    await _seed("l2", ahead=True)
    own_allocation = await _allocation()
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=RES,
            switch_device_id=SWITCH["l2"],
            port=ROW_PORT,
            vlan_assignment_id=own_allocation,
            status="FAILED",
            intended="ACTIVE",
            attempts=3,
            last_error="driver timeout",
        )
        s.add(row)
        await s.commit()
        row_id = row.id
    real_read = l2_membership_service.failed_memberships_for_reservation
    parked: list = []

    async def _read_then_sibling_parks(db, reservation_id):
        rows = await real_read(db, reservation_id)
        if not parked:
            parked.append(await _sibling_park("l2", row_id))
        return rows

    actions: list[str] = []

    async def on_call(action, method_kwargs):
        actions.append(action)

    with patch.object(
        l2_membership_service, "failed_memberships_for_reservation", new=_read_then_sibling_parks
    ):
        await _run_pass("reconcile", on_call)
    assert "delete_vlan" not in actions
    assert actions.count("remove_from_vlan") == 1
    async with TestSessionLocal() as s:
        assert (await s.get(VlanAssignment, own_allocation)).status == "ACTIVE"
    assert (await _row("l2", row_id))[:2] == ("FAILED", "RELEASED")


async def test_the_reconciles_l3_park_removes_the_routes_the_parked_pin_records():
    """Between the reconcile's read of a stale pin and its park at the pin's own step,
    a writer that does not claim records one more route on the pin (a key-based build
    failure, still intended ACTIVE). The deprovision removes every route the parked pin
    records, not only the ones the read saw."""
    from app.services import route_service

    row_id = await _seed_case("reconcile", "l3")
    extra = {"destination": "10.7.0.0/24", "next_hop": "10.7.0.1"}
    real_read = route_service.failed_route_assignments_for_reservation
    done: list = []

    async def _read_then_a_route_is_recorded(db, reservation_id):
        rows = await real_read(db, reservation_id)
        if not done:
            done.append(True)
            async with TestSessionLocal() as s:
                await route_service.record_route_failed(
                    s,
                    RES,
                    str(SWITCH["l3"]),
                    [ROW_ROUTE, extra],
                    1,
                    "driver timeout",
                    intended="ACTIVE",
                )
        return rows

    removed: list[str] = []

    async def on_call(action, method_kwargs):
        if action == "remove_route":
            removed.append((method_kwargs or {}).get("destination"))

    with patch.object(
        route_service,
        "failed_route_assignments_for_reservation",
        new=_read_then_a_route_is_recorded,
    ):
        await _run_pass("reconcile", on_call)
    assert removed == [AHEAD_ROUTE["destination"], ROW_ROUTE["destination"], extra["destination"]]
    assert (await _row("l3", row_id))[:2] == ("RELEASED", "RELEASED")


# --- A stale row a retry built after the reconcile read it ------------------------------


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_stale_row_built_since_the_reconciles_read_is_removed_once(layer):
    """Right after the reconcile reads the FAILED rows, a retry that read the intent
    before the save finishes the stale row's build: the row is ACTIVE with no claim.
    The reconcile reaches the row's step: its park answers the ACTIVE row as it is
    (nothing parked, nothing held), and the apply removes it through its ordinary
    release gate, as before #1823. Exactly one removal call for the row, and the row
    ends RELEASED with no stamp. A park answer declined for an ACTIVE row would leave
    the wire, membership, or route on the switch after its intent is gone."""
    import importlib

    row_id = await _seed_case("reconcile", layer)
    module_name, reader_name = READER[layer]
    module = importlib.import_module(module_name)
    real_read = getattr(module, reader_name)
    built: list = []

    async def _read_then_a_retry_builds_the_row(db, reservation_id):
        rows = await real_read(db, reservation_id)
        if not built and any(r.id == row_id for r in rows):
            async with TestSessionLocal() as s:
                row = await s.get(MODEL[layer], row_id)
                row.status, row.intended, row.attempts = "ACTIVE", "ACTIVE", 0
                row.last_error, row.claimed_until = None, None
                await s.commit()
            built.append(await _row(layer, row_id))
        return rows

    calls: list[str] = []

    async def on_call(action, method_kwargs):
        if _is_row_call(layer, action, method_kwargs):
            calls.append(action)

    with patch.object(module, reader_name, new=_read_then_a_retry_builds_the_row):
        await _run_pass("reconcile", on_call)
    assert built == [("ACTIVE", "ACTIVE", 0, None)]
    assert calls == [RELEASE_ACTION[layer]]
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")
    assert await _stamp(layer, row_id) is None


# --- The reconcile's park on a switch it cannot drive -----------------------------------


async def _reconcile_lone_stale_row(layer: str, *, load_error=None, login_error=None):
    """The reconcile of RES with only the stale row seeded; `load_driver` raises
    `load_error`, or every login answers a driver failure with `login_error`. Answers
    (the stale row's id, the driver actions called)."""
    row_id = await _seed(layer, ahead=False)
    calls: list[str] = []

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
        step=None,
    ):
        calls.append(action)
        if action == "login" and login_error is not None:
            return False, 3, login_error, None
        return True, 1, None, SUCCESS

    with ExitStack() as stack:
        _base_patches(stack)
        if load_error is not None:
            stack.enter_context(
                patch(
                    "app.services.driver_loader.load_driver",
                    new=AsyncMock(side_effect=load_error),
                )
            )
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await handle_wiring_changed(
            {"reservation_id": str(RES), "fork_version": 1},
            _db_session_factory(),
            reader=_reader(),
        )
    return row_id, calls


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_stale_row_on_a_switch_whose_driver_cannot_load_goes_to_the_retry_channels(
    layer,
):
    """The stale row's switch cannot be driven (its driver load raises a transient
    error). The reconcile still parks the row at its step, before the failure write,
    so the row ends FAILED intended RELEASED with the load's reason and only the load's
    one attempt (the park reset the build's three), no hold (the failure write clears
    it), and due for the next tick. Without the park the row would stay a FAILED build
    (L1, L2: no release gate admits it) or carry the build's attempts on (L3)."""
    from app.services.driver_loader import driver_load_failure_text

    error = RuntimeError("package store unreachable")
    row_id, calls = await _reconcile_lone_stale_row(layer, load_error=error)
    assert RELEASE_ACTION[layer] not in calls
    assert await _row(layer, row_id) == ("FAILED", "RELEASED", 1, driver_load_failure_text(error))
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_stale_row_on_a_switch_whose_login_fails_goes_to_the_retry_channels(layer):
    """The stale row's switch refuses the login (three attempts). The reconcile parks
    the row at its step before the failure write, so the row ends FAILED intended
    RELEASED with the login's reason and its three attempts, no hold, and due for the
    next tick; no removal is driven. (On L3 the park precedes the login whatever its
    outcome, so the load case above covers its only branch before the drive.)"""
    row_id, calls = await _reconcile_lone_stale_row(layer, login_error="login refused")
    assert RELEASE_ACTION[layer] not in calls
    assert await _row(layer, row_id) == (
        "FAILED",
        "RELEASED",
        3,
        "driver login failed: login refused",
    )
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)


# --- The teardown's hold, one switch at a time ------------------------------------------


async def _seed_row(layer: str, switch, *, key: int = 0, routes: int = 1, **values):
    """A FAILED intended-ACTIVE row of RES (attempts 3, a retryable reason) on `switch`,
    with `values` overriding any column; `key` varies the pair, port, or route."""
    common = {
        "reservation_id": RES,
        "status": "FAILED",
        "intended": "ACTIVE",
        "attempts": 3,
        "last_error": "driver timeout",
    }
    common.update(values)
    if layer == "l1":
        row = L1ConnectionAssignment(
            switch_device_id=switch, port_a=f"1/{key}/1", port_b=f"1/{key}/2", **common
        )
    elif layer == "l2":
        async with TestSessionLocal() as s:
            alloc = (
                await s.execute(
                    select(VlanAssignment.id).where(VlanAssignment.reservation_id == RES)
                )
            ).scalar()
        row = L2PortAssignment(
            switch_device_id=switch,
            port=f"1/{key}/9",
            vlan_assignment_id=alloc or await _allocation(),
            **common,
        )
    else:
        row = RouteAssignment(
            device_id=switch,
            routes=[
                {"destination": f"10.{key}.{n}.0/24", "next_hop": f"10.{key}.{n}.1"}
                for n in range(routes)
            ],
            **common,
        )
    async with TestSessionLocal() as s:
        s.add(row)
        await s.commit()
        return row.id


async def _seed_walk(layer: str) -> dict[str, uuid.UUID]:
    """One FAILED build row on each of the layer's three walk switches, on a frozen
    reservation. Answers {switch id: row id}."""
    rows = {str(switch): await _seed_row(layer, switch) for switch in WALK[layer]}
    await _freeze()
    return rows


def _switch_of(context) -> str:
    return str(context.get("HERD_device_id"))


async def _run_teardown(on_call) -> None:
    """The terminal teardown of RES, with `_run_driver_with_retry` answered by
    `on_call(action, method_kwargs, switch id)` before the call succeeds."""

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
        step=None,
    ):
        await on_call(action, method_kwargs, _switch_of(context))
        return True, 1, None, SUCCESS

    with ExitStack() as stack:
        _base_patches(stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await _teardown_from_ledgers(str(RES), _reader(), _db_session_factory())


async def _stamps(layer: str, row_ids) -> dict:
    return {row_id: await _stamp(layer, row_id) for row_id in row_ids}


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_teardowns_park_holds_one_walk_of_the_layers_largest_switch(layer):
    """The park's hold, read when the apply makes its first renewal (before any driver
    call of the layer), is one switch's walk of the layer's largest switch, counted
    from every row the layer may remove there: on L1 an ACTIVE pair and a parked build
    on one switch and a lone build on another (four actions); on L2 an ACTIVE
    membership, a parked build, and three rows that owe a lost join's removal on one
    switch (seven actions: the owed rows count) and a lone build on another. Not
    the sum of the layer, not the smaller switch. The renewal at each switch's start
    then sizes its own walk. On L3, with a parked pin of one route, a parked pin of four,
    and an ACTIVE pin of six on a third switch, the hold is one row's claim budget."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    big, small = WALK[layer][0], WALK[layer][1]
    if layer == "l1":
        parked = [await _seed_row(layer, big, key=1), await _seed_row(layer, small, key=2)]
        await _seed_row(layer, big, key=3, status="ACTIVE", attempts=0, last_error=None)
        actions = 4
    elif layer == "l2":
        parked = [await _seed_row(layer, big, key=1), await _seed_row(layer, small, key=2)]
        await _seed_row(layer, big, key=3, status="ACTIVE", attempts=0, last_error=None)
        for key in (4, 5, 6):
            await _seed_row(
                layer,
                big,
                key=key,
                intended="RELEASED",
                attempts=0,
                last_error=JOIN_UNDO_PENDING_REMOVAL,
            )
        actions = 7
    else:
        parked = [await _seed_row(layer, small, key=1), await _seed_row(layer, big, routes=4)]
        await _seed_row(
            layer, WALK[layer][2], key=2, routes=6, status="ACTIVE", attempts=0, last_error=None
        )
    await _freeze()
    real_renew = ParkHolds.renew
    observed: dict = {}

    async def _renew(self, get_db_session, model, switch_ids, budget, **how):
        if model is MODEL[layer] and "stamps" not in observed:
            observed["now"] = datetime.now(timezone.utc)
            observed["stamps"] = await _stamps(layer, parked)
        return await real_renew(self, get_db_session, model, switch_ids, budget, **how)

    async def on_call(action, method_kwargs, switch):
        return None

    started = datetime.now(timezone.utc)
    with patch.object(ParkHolds, "renew", new=_renew):
        await _run_teardown(on_call)
    walk = claim_budget()
    if layer != "l3":
        walk = switch_walk_budget(actions)
        assert walk > switch_walk_budget(actions - 1)
    for stamp in observed["stamps"].values():
        assert started + walk <= stamp <= observed["now"] + walk
    for row_id in parked:
        assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_teardown_that_dies_on_a_switch_leaves_the_rows_ahead_held_one_switch_walk(
    layer,
):
    """Three switches, one parked row on each. The process dies inside the removal on
    the second switch (simulated: the call raises and the end-of-pass clear does
    nothing, as for a dead process). The first switch's row is RELEASED. The two rows
    it had not finished (the dying switch's own and the third switch's) are parked and
    held, on L1 and L2 by the one renewal made at the dying switch's start, the same stamp
    on both, at most one switch's walk (three actions, 13 minutes) after the death, not a walk
    of the layer. On L3 the dying switch's pin was started since, and both stamps end at most
    one row's claim budget (5 minutes) after the death. The due select leaves them out until
    that stamp and answers both from it on."""
    rows = await _seed_walk(layer)
    removed: list[str] = []
    observed: dict = {}

    async def on_call(action, method_kwargs, switch):
        if action != RELEASE_ACTION[layer]:
            return
        removed.append(switch)
        if len(removed) == 2:
            observed["death"] = datetime.now(timezone.utc)
            raise RuntimeError("process died")

    with patch.object(ParkHolds, "clear", new=AsyncMock(return_value=0)):
        with pytest.raises(RuntimeError):
            await _run_teardown(on_call)
    first, dying = removed
    (third,) = set(rows) - {first, dying}
    assert (await _row(layer, rows[first]))[:2] == ("RELEASED", "RELEASED")
    ahead = [rows[dying], rows[third]]
    stamps = await _stamps(layer, ahead)
    if layer != "l3":
        assert len(set(stamps.values())) == 1, "one renewal at the dying switch's start"
    held_for = claim_budget() if layer == "l3" else switch_walk_budget(3)
    for stamp in stamps.values():
        assert observed["death"] < stamp <= observed["death"] + held_for
    for row_id in ahead:
        assert await _row(layer, row_id) == ("FAILED", "RELEASED", 0, TEARDOWN_REASON[layer])
    first_end, last_end = min(stamps.values()), max(stamps.values())
    assert not set(ahead) & await _due_ids(layer, now=first_end - timedelta(microseconds=1))
    assert set(ahead) <= await _due_ids(layer, now=last_end)


class _Clock(datetime):
    """`wiring_claim`'s clock, moved forward by `offset`: the teardown's renewals and
    parks and every claim read it, so a switch can take minutes of this clock."""

    offset = timedelta(0)

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + cls.offset


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_teardown_slower_than_a_row_budget_per_switch_still_holds_the_last_row(layer):
    """Three switches, one parked row on each. Each of the first two switches takes ten
    minutes of the claims' clock inside its removal, longer than one row's budget (five
    minutes) and under one switch's walk (13), so the pass reaches the third switch
    twenty minutes after its parks, past the park's own hold. The third switch's row is
    still held when its removal starts: renewed at that switch's start (after the second
    switch's removal ended), the due select at that instant leaves it out and a claim
    of it is lost. The row is then removed once and released. On L3, where a hold is one
    row's budget and no call lasts so long, every call takes 90 seconds instead: nine minutes
    for the first two switches, and the pins ahead are renewed between their calls."""
    rows = await _seed_walk(layer)
    removed: list[str] = []
    observed: dict = {}

    async def on_call(action, method_kwargs, switch):
        if layer == "l3":
            for row_id in {rows[s] for s in rows if s not in removed}:
                assert row_id not in await _due_ids(layer, now=_Clock.now(timezone.utc))
            _Clock.offset += timedelta(seconds=90)
        if action != RELEASE_ACTION[layer]:
            return
        removed.append(switch)
        if len(removed) < 3:
            _Clock.offset += timedelta(minutes=0 if layer == "l3" else 10)
            observed["ahead_done"] = _Clock.now(timezone.utc)
            return
        now = _Clock.now(timezone.utc)
        row_id = rows[switch]
        observed["offset"] = _Clock.offset
        observed["now"] = now
        observed["stamp"] = await _stamp(layer, row_id)
        observed["due"] = await _due_ids(layer, now=now)
        observed["claim"] = await _claim(layer, row_id)

    _Clock.offset = timedelta(0)
    with patch("app.services.wiring_claim.datetime", _Clock):
        await _run_teardown(on_call)
    last = rows[removed[2]]
    assert len(set(removed)) == 3
    if layer == "l3":
        assert observed["offset"] == timedelta(minutes=12), "eight calls of 90 s before its end"
        assert observed["now"] < observed["stamp"] <= observed["now"] + claim_budget()
    else:
        walk = switch_walk_budget(3)
        assert observed["offset"] == timedelta(minutes=20), "the switches ahead took 20 minutes"
        assert observed["ahead_done"] + walk <= observed["stamp"] <= observed["now"] + walk
    assert last not in observed["due"]
    assert observed["claim"] == (False, True)
    for row_id in rows.values():
        assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("seconds", [1, 90], ids=["quick", "slow"])
async def test_the_pins_after_a_switch_of_many_routes_stay_held(seconds):
    """Three switches with a parked pin of ten routes each (WIRE-CLAIM-13). With calls of 90
    seconds one switch takes eighteen minutes, and the pins after it are renewed between its
    calls: none is due before any call. With quick calls they keep the one stamp of the
    switch's start."""
    rows = {str(switch): await _seed_row("l3", switch, routes=10) for switch in WALK["l3"]}
    await _freeze()
    stamps: dict = {}

    async def on_call(action, method_kwargs, switch):
        stamps.setdefault(switch, {})
        due = await _due_ids("l3", now=_Clock.now(timezone.utc))
        for later in set(rows) - set(stamps):
            assert rows[later] not in due
            stamps[switch].setdefault(later, set()).add(await _stamp("l3", rows[later]))
        _Clock.offset += timedelta(seconds=seconds)

    _Clock.offset = timedelta(0)
    with patch("app.services.wiring_claim.datetime", _Clock):
        await _run_teardown(on_call)
    assert [len(after) for after in stamps.values()] == [2, 1, 0]
    for after in stamps.values():
        for seen in after.values():
            assert len(seen) == 1 if seconds == 1 else len(seen) >= 5
    for row_id in rows.values():
        assert (await _row("l3", row_id))[:2] == ("RELEASED", "RELEASED")


async def test_a_slow_switch_is_reached_before_its_pin_s_hold_ends():
    """Three switches with a parked pin of one route each, calls of 90 seconds, and 240 seconds
    for each switch's reads and driver load, in which nothing renews. The renewal at a switch's
    start covers them: when its pin is started, neither it nor a later one is due."""
    rows = {str(switch): await _seed_row("l3", switch) for switch in WALK["l3"]}
    await _freeze()
    real, started = nats_consumer.start_l3_step, []

    async def _start(db, reservation_id, device_id, *args, **kwargs):
        _Clock.offset += timedelta(seconds=240)
        started.append(str(device_id))
        due = await _due_ids("l3", now=_Clock.now(timezone.utc))
        assert not due & {rows[s] for s in rows if s not in started[:-1]}
        return await real(db, reservation_id, device_id, *args, **kwargs)

    async def on_call(action, method_kwargs, switch):
        _Clock.offset += timedelta(seconds=90)

    _Clock.offset = timedelta(0)
    with (
        patch("app.services.wiring_claim.datetime", _Clock),
        patch.object(nats_consumer, "start_l3_step", _start),
    ):
        await _run_teardown(on_call)
    assert sorted(started) == sorted(rows)
    for row_id in rows.values():
        assert (await _row("l3", row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_teardowns_renewal_leaves_a_stamp_another_pass_wrote(layer):
    """Three switches, one parked row on each. Inside the first switch's removal,
    another pass takes one of the rows ahead (its stamp replaced by that pass's live
    claim, as when this pass's hold lapsed and a retry claimed the row). The teardown's
    renewal compares the stamp it wrote, so it leaves that stamp as it is and finds the
    row no longer its own: the row gets no removal call and no write from this pass
    (its park values and the other pass's stamp stay, the end-of-pass clear leaves it
    too), while the other row ahead is removed as usual."""
    rows = await _seed_walk(layer)
    removed: list[str] = []
    observed: dict = {}
    other = datetime.now(timezone.utc) + timedelta(hours=1)

    async def on_call(action, method_kwargs, switch):
        if action != RELEASE_ACTION[layer]:
            return
        removed.append(switch)
        if len(removed) == 1:
            taken = next(s for s in rows if s != switch)
            observed["taken"] = taken
            async with TestSessionLocal() as s:
                (await s.get(MODEL[layer], rows[taken])).claimed_until = other
                await s.commit()

    await _run_teardown(on_call)
    taken = observed["taken"]
    assert taken not in removed
    assert len(removed) == 2
    assert await _row(layer, rows[taken]) == ("FAILED", "RELEASED", 0, TEARDOWN_REASON[layer])
    assert await _stamp(layer, rows[taken]) == other
    for switch, row_id in rows.items():
        if switch != taken:
            assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


async def test_a_teardowns_lost_l2_row_does_not_bring_its_allocation_into_the_pass_check():
    """The teardown's sibling of the reconcile's declined park on L2: two switches, one
    parked build on each, each row the only membership of an allocation of its own.
    Inside the first switch's removal another pass takes the other row (its stamp
    replaced), so the renewal at the other switch's start loses it. That row is left to
    the other pass, so its allocation is not checked for release by this pass's apply:
    it stays ACTIVE (the reservation-wide check that follows leaves it too, since a
    FAILED membership still names it). The allocation of the row the pass removed is
    released as usual."""
    switches = WALK["l2"][:2]
    rows: dict[str, uuid.UUID] = {}
    allocations: dict[str, uuid.UUID] = {}
    for key, switch in enumerate(switches, start=1):
        allocations[str(switch)] = await _allocation()
        async with TestSessionLocal() as s:
            row = L2PortAssignment(
                reservation_id=RES,
                switch_device_id=switch,
                port=f"1/{key}/9",
                vlan_assignment_id=allocations[str(switch)],
                status="FAILED",
                intended="ACTIVE",
                attempts=3,
                last_error="driver timeout",
            )
            s.add(row)
            await s.commit()
            rows[str(switch)] = row.id
    await _freeze()
    removed: list[str] = []
    observed: dict = {}
    other = datetime.now(timezone.utc) + timedelta(hours=1)

    async def on_call(action, method_kwargs, switch):
        if action != "remove_from_vlan":
            return
        removed.append(switch)
        if len(removed) == 1:
            taken = next(s for s in rows if s != switch)
            observed["taken"] = taken
            async with TestSessionLocal() as s:
                (await s.get(L2PortAssignment, rows[taken])).claimed_until = other
                await s.commit()

    await _run_teardown(on_call)
    taken = observed["taken"]
    (reached,) = removed
    assert reached != taken
    assert await _row("l2", rows[taken]) == ("FAILED", "RELEASED", 0, TEARDOWN_REASON["l2"])
    async with TestSessionLocal() as s:
        assert (await s.get(VlanAssignment, allocations[taken])).status == "ACTIVE"
        assert (await s.get(VlanAssignment, allocations[reached])).status == "RELEASED"


async def test_a_renewal_compares_the_stamp_this_pass_wrote():
    """`ParkHolds.renew` on its own: of three rows this pass holds, the one on a switch
    not named is left as it is; the one whose stamp is still this pass's gets the new
    stamp, in the database and in the ledger (so the end-of-pass clear matches it); the
    one whose stamp another pass replaced keeps that stamp, leaves the ledger, and its
    key is lost. The clear then frees only the renewed row."""
    first, second, elsewhere = WALK["l1"]
    ids = [
        await _seed_row("l1", first, key=1),
        await _seed_row("l1", second, key=2),
        await _seed_row("l1", elsewhere, key=3),
    ]
    mine = datetime.now(timezone.utc) + timedelta(minutes=5)
    other = datetime.now(timezone.utc) + timedelta(hours=1)
    holds = ParkHolds()
    keys = {}
    async with TestSessionLocal() as s:
        for row_id in ids:
            row = await s.get(L1ConnectionAssignment, row_id)
            row.claimed_until = mine
            keys[row_id] = (str(row.switch_device_id), row.port_a, row.port_b)
            holds.record(L1ConnectionAssignment, row_id, mine, keys[row_id])
        await s.commit()
    async with TestSessionLocal() as s:
        (await s.get(L1ConnectionAssignment, ids[1])).claimed_until = other
        await s.commit()

    before = datetime.now(timezone.utc)
    await holds.renew(
        _db_session_factory(),
        L1ConnectionAssignment,
        [str(first), str(second)],
        timedelta(minutes=13),
    )
    renewed = await _stamp("l1", ids[0])
    assert (
        before + timedelta(minutes=13)
        <= renewed
        <= datetime.now(timezone.utc) + timedelta(minutes=13)
    )
    assert await _stamp("l1", ids[1]) == other
    assert await _stamp("l1", ids[2]) == mine
    assert holds.is_lost(L1ConnectionAssignment, keys[ids[1]])
    assert not holds.is_lost(L1ConnectionAssignment, keys[ids[0]])
    assert sorted((row_id, _utc(stamp)) for _m, row_id, stamp in holds.held) == sorted(
        [(ids[0], renewed), (ids[2], mine)]
    )
    assert await holds.clear(_db_session_factory()) == 2
    assert await _stamp("l1", ids[0]) is None
    assert await _stamp("l1", ids[1]) == other


async def test_a_renewal_whose_session_close_is_cancelled_still_lets_the_clear_free_the_row():
    """`ParkHolds.renew` commits the new stamp, and the cancellation of the pass lands
    while the renewal's session closes, after that commit. The ledger already holds the
    committed stamp, so the end-of-pass clear frees the row at once; a ledger still on
    the park's stamp would match nothing and leave the row held one switch's walk."""
    switch = WALK["l1"][0]
    row_id = await _seed_row("l1", switch, key=1)
    mine = datetime.now(timezone.utc) + timedelta(minutes=5)
    holds = ParkHolds()
    async with TestSessionLocal() as s:
        row = await s.get(L1ConnectionAssignment, row_id)
        row.claimed_until = mine
        key = (str(row.switch_device_id), row.port_a, row.port_b)
        await s.commit()
    holds.record(L1ConnectionAssignment, row_id, mine, key)
    sessions = _db_session_factory()

    class _CancelledOnClose:
        async def __aenter__(self):
            self._inner = sessions()
            return await self._inner.__aenter__()

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await holds.renew(
            lambda: _CancelledOnClose(),
            L1ConnectionAssignment,
            [str(switch)],
            timedelta(minutes=13),
        )
    renewed = await _stamp("l1", row_id)
    assert renewed is not None and renewed > mine, "the renewal committed"
    assert await holds.clear(sessions) == 1
    assert await _stamp("l1", row_id) is None
