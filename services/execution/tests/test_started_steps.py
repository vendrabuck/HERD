"""The starts of `wiring_step`, one decision at a time (WIRE-STEP-1, WIRE-STEP-2): what a step
admits, which row a pass may take, what the write leaves on the row, and what a pass that may
not start leaves alone. Whole passes are in test_every_change_is_recorded_before_it_is_driven.py."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import wiring_step
from app.services.l1_assignment_service import (
    TEARDOWN_PENDING_DISCONNECT,
    freeze_reservation_wiring,
)
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    LANDED_JOIN_PENDING_REMOVAL,
)
from app.services.vlan_define import DefineClaim
from app.services.vlan_service import NumberHold
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_budget,
    claim_is_live,
    claim_until,
    in_utc,
)
from app.services.wiring_due import (
    CONNECT_STARTED,
    DISCONNECT_STARTED,
    PROVISION_STARTED,
    ROUTE_REMOVAL_STARTED,
    ROUTE_REPLACEMENT_STARTED,
)
from app.services.wiring_step import (
    StartedStep,
    commit_start,
    owe_a_started_step,
    start_l1_step,
    start_l3_step,
    start_vlan_create,
    start_vlan_delete,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)

RES, SWITCH, OTHER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
PINNED = "recorded hop unresolvable: switch not found"
A, B = {"destination": "10.0.1.0/24"}, {"destination": "10.0.2.0/24"}


def _in(seconds: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
async def _tables():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _add(model, **values) -> uuid.UUID:
    async with Sessions() as s:
        row = model(id=uuid.uuid4(), reservation_id=RES, **values)
        s.add(row)
        await s.commit()
        return row.id


async def _pair(a: str = "p1", b: str = "p2", status: str = "ACTIVE", **values) -> uuid.UUID:
    values = {"intended": "ACTIVE", "attempts": 0, **values}
    return await _add(
        L1ConnectionAssignment, switch_device_id=SWITCH, port_a=a, port_b=b, status=status, **values
    )


async def _pin(status: str = "ACTIVE", **values) -> uuid.UUID:
    values = {"intended": "ACTIVE", "attempts": 0, "routes": [A], **values}
    return await _add(RouteAssignment, device_id=SWITCH, status=status, **values)


async def _get(model, row_id):
    async with Sessions() as s:
        return await s.get(model, row_id)


async def _start(intended: str, ports=("p1", "p2"), **how):
    how.setdefault("claims", WiringRowClaims())
    async with Sessions() as s:
        step = await start_l1_step(s, RES, SWITCH, ports, intended, **how)
        assert not s.in_transaction()
        return step


# --- what a step admits ---


CALLS = {
    "connect_ports": {"port_a": "p1", "port_b": "p2"},
    "disconnect_ports": {"port_a": "p1", "port_b": "p2"},
    "add_to_vlan": {"port": "p1", "vlan_id": 5},
    "remove_from_vlan": {"port": "p1", "vlan_id": 5},
    "configure_route": {"route": A},
    "remove_route": {"route": A},
    "create_vlan": {"vlan_id": 5},
    "delete_vlan": {"vlan_id": 5},
}


def _step(model, intended, ports=()) -> StartedStep:
    return StartedStep(
        uuid.uuid4(), SWITCH, wiring_step._MAY_ASK[(model, intended)], frozenset(ports)
    )


@pytest.mark.parametrize(
    "model, intended, ports, admitted",
    [
        (L1ConnectionAssignment, "ACTIVE", ("p1", "p2"), {"connect_ports"}),
        (L1ConnectionAssignment, "RELEASED", ("p1", "p2"), {"disconnect_ports"}),
        (L2PortAssignment, "ACTIVE", ("p1",), {"add_to_vlan", "remove_from_vlan"}),
        (L2PortAssignment, "RELEASED", ("p1",), {"remove_from_vlan"}),
        (RouteAssignment, "ACTIVE", (), {"configure_route", "remove_route"}),
        (RouteAssignment, "RELEASED", (), {"remove_route"}),
    ],
)
def test_a_step_admits_its_own_calls_on_its_own_switch(model, intended, ports, admitted):
    step = _step(model, intended, ports)
    assert {a for a, kwargs in CALLS.items() if step.admits(a, SWITCH, kwargs)} == admitted
    assert {a for a, kwargs in CALLS.items() if step.admits(a, str(SWITCH), kwargs)} == admitted
    assert not any(step.admits(a, OTHER, kwargs) for a, kwargs in CALLS.items())


@pytest.mark.parametrize(
    "kwargs, admitted",
    [
        ({"port_a": "p2", "port_b": "p1"}, True),
        ({"port_a": "p1", "port_b": "p3"}, False),
        ({"port_a": "p1"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_a_step_admits_exactly_its_ports(kwargs, admitted):
    step = _step(L1ConnectionAssignment, "ACTIVE", ("p1", "p2"))
    assert step.admits("connect_ports", SWITCH, kwargs) is admitted


# --- which row a pass may take ---


@pytest.mark.parametrize(
    "status, holds_it, build, removal",
    [
        (None, False, True, False),
        ("ACTIVE", False, False, True),
        ("owed", False, True, True),
        ("pending", False, True, False),
        ("owed", True, False, False),
        ("pending", True, False, False),
    ],
)
@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
def test_which_row_a_save_may_take(status, holds_it, build, removal, intended):
    """`owed` and `pending` are FAILED rows intended RELEASED and ACTIVE. The save is told of a
    pass that drives the line the other way, and of no other."""
    row, holds = None, ParkHolds()
    direction = {"owed": "RELEASED", "pending": "ACTIVE"}.get(status)
    if status is not None:
        row = SimpleNamespace(
            id=uuid.uuid4(),
            status="FAILED" if direction else status,
            intended=direction or "ACTIVE",
            claimed_until=_in(300) if holds_it else None,
        )
    may = wiring_step._may_take(row, ("key",), intended, None, WiringRowClaims(), holds)
    assert may is (build if intended == "ACTIVE" else removal)
    assert holds.opposed == ({("key",)} if holds_it and direction != intended else set())


async def test_a_retry_s_row_is_taken_only_under_its_own_claim():
    row_id = await _pair(status="FAILED", last_error="boom", attempts=1)
    claims = WiringRowClaims()
    async with Sessions() as s:
        assert await claims.claim(s, L1ConnectionAssignment, row_id, intended="ACTIVE")
    row = await _get(L1ConnectionAssignment, row_id)
    taken = (("key",), "ACTIVE", row_id, claims, None)
    assert wiring_step._may_take(row, *taken) is True
    row.claimed_until = in_utc(row.claimed_until) + timedelta(seconds=1)
    assert wiring_step._may_take(row, *taken) is False
    assert wiring_step._may_take(None, *taken) is False


# --- what the write leaves on the row ---


async def test_a_connect_starts_on_a_new_row():
    claims, holds = WiringRowClaims(), ParkHolds()
    step = await _start("ACTIVE", ("p2", "p1"), claims=claims, holds=holds)
    row = await _get(L1ConnectionAssignment, step.row_id)
    assert (row.status, row.intended, row.attempts) == ("FAILED", "ACTIVE", 0)
    assert (row.port_a, row.port_b, row.last_error) == ("p1", "p2", CONNECT_STARTED)
    assert in_utc(row.claimed_until) == in_utc(claims.held[row.id])
    assert holds.driven == {(L1ConnectionAssignment, row.id)}


@pytest.mark.parametrize(
    "intended, other",
    [("ACTIVE", "RELEASED"), ("RELEASED", "ACTIVE")],
)
async def test_a_started_row_is_held_in_its_own_direction(intended, other):
    if intended == "RELEASED":
        await _pair()
    claims = WiringRowClaims()
    step = await _start(intended, claims=claims)
    async with Sessions() as s:
        assert await claims.claim(s, L1ConnectionAssignment, step.row_id, intended=intended)
        assert not await claims.claim(s, L1ConnectionAssignment, step.row_id, intended=other)
    assert claims.wrong_direction == {step.row_id}


async def test_a_started_connect_names_its_cable():
    """Also when the pass is cut off: the record that would name it never comes."""
    cable, other = uuid.uuid4(), uuid.uuid4()
    step = await _start("ACTIVE", physical_connection_id=str(cable))
    assert (await _get(L1ConnectionAssignment, step.row_id)).physical_connection_id == cable
    for had, now in ((None, cable), (other, other)):
        row_id = await _pair("p3", "p4", status="FAILED", physical_connection_id=had)
        await _start("ACTIVE", ("p3", "p4"), physical_connection_id=str(cable))
        row = await _get(L1ConnectionAssignment, row_id)
        assert row.physical_connection_id == now
        async with Sessions() as s:
            await s.delete(await s.get(L1ConnectionAssignment, row_id))
            await s.commit()


async def test_a_start_keeps_the_longer_claim_of_its_own_pass():
    own = _in(4000)
    row_id = await _pair(status="FAILED", intended="RELEASED", claimed_until=own, last_error="x")
    row = await _get(L1ConnectionAssignment, row_id)
    async with Sessions() as s:
        step = await commit_start(
            s,
            row,
            None,
            {},
            intended="RELEASED",
            budget=timedelta(seconds=10),
            claims=WiringRowClaims(),
            holds=None,
            device_id=SWITCH,
        )
    assert step.row_id == row_id
    assert in_utc((await _get(L1ConnectionAssignment, row_id)).claimed_until) == own


async def test_a_row_written_since_it_was_read_is_not_started():
    row_id = await _pair()
    stale = await _get(L1ConnectionAssignment, row_id)
    async with Sessions() as s:
        (await s.get(L1ConnectionAssignment, row_id)).attempts = 2
        await s.commit()
    claims, holds = WiringRowClaims(), ParkHolds()
    async with Sessions() as s:
        step = await commit_start(
            s,
            stale,
            None,
            {"last_error": DISCONNECT_STARTED},
            intended="RELEASED",
            budget=timedelta(seconds=10),
            claims=claims,
            holds=holds,
            device_id=SWITCH,
        )
        assert step is None and not s.in_transaction()
    row = await _get(L1ConnectionAssignment, row_id)
    assert (row.status, row.claimed_until, claims.held, holds.driven) == ("ACTIVE", None, {}, set())


@pytest.mark.parametrize(
    "status, intended, reason, kept",
    [
        ("ACTIVE", "ACTIVE", None, DISCONNECT_STARTED),
        ("FAILED", "ACTIVE", "boom", DISCONNECT_STARTED),
        ("FAILED", "RELEASED", "boom", "boom"),
        ("FAILED", "RELEASED", TEARDOWN_PENDING_DISCONNECT, TEARDOWN_PENDING_DISCONNECT),
        ("FAILED", "RELEASED", PINNED, DISCONNECT_STARTED),
        ("FAILED", "RELEASED", None, DISCONNECT_STARTED),
        ("FAILED", "RELEASED", LANDED_JOIN_PENDING_REMOVAL, LANDED_JOIN_PENDING_REMOVAL),
        (
            "FAILED",
            "RELEASED",
            f"{PINNED}; {LANDED_JOIN_PENDING_REMOVAL}",
            LANDED_JOIN_PENDING_REMOVAL,
        ),
    ],
)
def test_a_removal_that_was_owed_keeps_why(status, intended, reason, kept):
    row = SimpleNamespace(status=status, intended=intended, last_error=reason)
    assert wiring_step._removal_reason(row, DISCONNECT_STARTED) == kept


# --- a port carries one cross-connect ---


async def test_the_pair_s_own_claimed_rows_are_not_another_pass():
    """Two rows of one retry batch that share a port: the second is under this pass's claim."""
    first = await _pair("p1", "p2", "FAILED", last_error="boom", attempts=1)
    second = await _pair("p1", "p3", "FAILED", last_error="boom", attempts=1)
    claims = WiringRowClaims()
    async with Sessions() as s:
        assert await claims.claim(s, L1ConnectionAssignment, second, intended="ACTIVE")
    assert (await _start("ACTIVE", claims=claims, row_id=first)).row_id == first


@pytest.mark.parametrize("lasts, started", [(300, False), (-1, True)])
async def test_a_connect_waits_while_another_pass_drives_one_of_its_ports(lasts, started):
    await _pair("p2", "p3", "FAILED", claimed_until=_in(lasts), last_error=CONNECT_STARTED)
    holds = ParkHolds()
    step = await _start("ACTIVE", holds=holds)
    assert (step is not None) is started
    assert holds.opposed == (set() if started else {(str(SWITCH), "p2", "p3")})


async def test_a_disconnect_does_not_wait_for_a_row_on_one_of_its_ports():
    await _pair()
    await _pair("p2", "p3", "FAILED", claimed_until=_in(300), last_error=CONNECT_STARTED)
    assert await _start("RELEASED") is not None


# --- once the reservation has ended ---


@pytest.mark.parametrize("retried", [False, True])
async def test_no_build_is_started_once_the_wiring_is_frozen(retried):
    """A retry gives its claim back, so the row is not left held by a pass that drives nothing."""
    row_id = await _pair(status="FAILED", last_error="boom", attempts=1)
    pin_id = await _pin("FAILED", last_error="boom", attempts=1)
    async with Sessions() as s:
        await freeze_reservation_wiring(s, RES)
        await s.commit()
    claims = WiringRowClaims()
    how = {"claims": claims, "row_id": row_id if retried else None}
    assert await _start("ACTIVE", **how) is None
    how["row_id"] = pin_id if retried else None
    async with Sessions() as s:
        assert (
            await start_l3_step(s, RES, SWITCH, "ACTIVE", [("configure_route", A)], **how) is None
        )
    for model, one in ((L1ConnectionAssignment, row_id), (RouteAssignment, pin_id)):
        row = await _get(model, one)
        assert (row.last_error, row.claimed_until, row.attempts) == ("boom", None, 1)
    assert claims.lost == ({row_id, pin_id} if retried else set())


@pytest.mark.parametrize(
    "status, intended, now",
    [
        ("FAILED", "ACTIVE", ("FAILED", "RELEASED", 0, TEARDOWN_PENDING_DISCONNECT)),
        ("FAILED", "RELEASED", ("FAILED", "RELEASED", 2, "why")),
        ("ACTIVE", "ACTIVE", ("ACTIVE", "ACTIVE", 2, "why")),
    ],
)
async def test_the_teardown_turns_a_started_build_and_nothing_else(status, intended, now):
    until = _in(300)
    row_id = await _pair(
        status=status, intended=intended, attempts=2, last_error="why", claimed_until=until
    )
    async with Sessions() as s:
        await owe_a_started_step(s, L1ConnectionAssignment, row_id)
    row = await _get(L1ConnectionAssignment, row_id)
    assert (row.status, row.intended, row.attempts, row.last_error) == now
    assert claim_is_live(row.claimed_until) and in_utc(row.claimed_until) == until


# --- a whole switch's pin ---


async def _start_pin(intended, configures=(), removes=(), **how):
    how.setdefault("claims", WiringRowClaims())
    drive = [("remove_route", r) for r in removes] + [("configure_route", r) for r in configures]
    async with Sessions() as s:
        step = await start_l3_step(s, RES, SWITCH, intended, drive, **how)
        assert not s.in_transaction()
        return step


async def test_a_provision_names_what_the_pin_had_and_what_it_configures():
    await _pin("FAILED", intended="RELEASED", last_error="boom", attempts=1)
    step = await _start_pin("ACTIVE", [B], [A])
    row = await _get(RouteAssignment, step.row_id)
    assert row.intended == "ACTIVE" and row.routes == [A, B]
    assert row.last_error == ROUTE_REPLACEMENT_STARTED  # it removes one of them


async def test_a_deprovision_leaves_the_pin_s_routes():
    await _pin(routes=[A, B])
    step = await _start_pin("RELEASED", removes=[A, B])
    row = await _get(RouteAssignment, step.row_id)
    assert (row.intended, row.last_error) == ("RELEASED", ROUTE_REMOVAL_STARTED)
    assert row.routes == [A, B]


@pytest.mark.parametrize(
    "intended, configures, removes",
    [("RELEASED", [], [A]), ("ACTIVE", [A], [])],
    ids=["removal", "provision"],
)
async def test_a_drive_that_leaves_out_a_route_of_the_pin_starts_nothing(
    intended, configures, removes
):
    row_id = await _pin("FAILED", intended="RELEASED", routes=[A, B], last_error="boom")
    holds = ParkHolds()
    assert await _start_pin(intended, configures, removes, holds=holds) is None
    assert holds.opposed == {(str(SWITCH), str(row_id))}
    assert (await _get(RouteAssignment, row_id)).last_error == "boom"


@pytest.mark.parametrize(
    "asked, pin, told",
    [
        ([A], {"last_error": PROVISION_STARTED}, False),
        ([A, B], {"last_error": PROVISION_STARTED}, True),
        ([B], {"last_error": PROVISION_STARTED}, True),
        ([A], {"last_error": ROUTE_REPLACEMENT_STARTED}, True),
        ([A], {"last_error": "boom"}, True),  # claimed by a retry, and not started yet
        ([A], {"status": "ACTIVE", "claimed_until": None}, False),
        ([B], {"status": "ACTIVE", "claimed_until": None}, True),
    ],
)
async def test_a_save_is_told_of_a_provision_with_other_routes(asked, pin, told):
    row_id = await _pin(**{"status": "FAILED", "claimed_until": _in(300), **pin})
    holds = ParkHolds()
    assert await _start_pin("ACTIVE", asked, holds=holds) is None
    assert holds.opposed == ({(str(SWITCH), str(row_id))} if told else set())


async def test_a_save_is_told_when_the_pin_its_delta_was_planned_on_moved():
    row_id = await _pin(routes=[A, B])
    holds = ParkHolds()
    assert await _start_pin("ACTIVE", [B], holds=holds, previous_routes=[A]) is None
    assert holds.opposed == {(str(SWITCH), str(row_id))}


# --- a VLAN's definition: the allocation is the record ---


@pytest.mark.parametrize(
    "status, scope, started",
    [
        ("ACTIVE", [str(SWITCH)], True),
        ("ACTIVE", [str(OTHER)], False),
        ("ACTIVE", None, False),
        ("RELEASED", [str(SWITCH)], False),
    ],
)
async def test_a_vlan_is_created_only_where_its_allocation_says(status, scope, started):
    va = await _add(
        VlanAssignment, vlan_id=5, fabric_id=uuid.uuid4(), status=status, switch_device_ids=scope
    )
    async with Sessions() as s:
        claim = DefineClaim()
        step = await start_vlan_create(s, va, str(SWITCH), claim)
        assert not s.in_transaction()
    assert (step is not None) is started
    assert claim.refusal == (None if started else JOIN_LOST_ALLOCATION_RELEASED)
    if step:
        assert step.admits("create_vlan", SWITCH, {"vlan_id": 5})
        assert not step.admits("delete_vlan", SWITCH, {"vlan_id": 5})


@pytest.mark.parametrize("status, started", [("ACTIVE", False), ("RELEASED", True)])
@pytest.mark.parametrize("listed", [None, [str(OTHER)], [str(SWITCH)]])
async def test_a_vlan_is_deleted_only_where_its_released_allocation_lists_it(
    status, started, listed
):
    until = claim_until(claim_budget())
    va = await _add(
        VlanAssignment,
        vlan_id=5,
        fabric_id=uuid.uuid4(),
        status=status,
        created_switch_ids=listed,
        number_held_until=until,
    )
    async with Sessions() as s:
        step = await start_vlan_delete(s, va, str(SWITCH), NumberHold(until))
        assert not s.in_transaction()
    now = (await _get(VlanAssignment, va)).created_switch_ids
    assert now == (sorted({*(listed or []), str(SWITCH)}) if started else listed)
    assert (step is not None) is started
    if step:
        assert step.admits("delete_vlan", SWITCH, {"vlan_id": 5})
        assert not step.admits("create_vlan", SWITCH, {"vlan_id": 5})
