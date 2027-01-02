"""Unit tests for the VLAN definition lifecycle (issue #442, Option B).

Covers the transit-inclusive definition-scope derivation (membership switches plus
trunk-transit switches, through-L1 hops, a transit-only switch), define-before-first-add
ordering, create-failure parking the dependent membership build (retryable, correct
last_error, allocation kept), delete_vlan on last-free per switch, the supersession
guard (delete skipped when the number was re-allocated on the fabric), delete-failure
log-and-continue (allocation stays RELEASED, nothing parked), and idempotent
redelivery/heal of the whole apply. Same harness as test_nats_consumer_l2_reconcile:
in-memory SQLite, mocked sandbox, driven through handle_wiring_changed.
"""

import json
import logging
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import (
    _derive_l2_definition_scope,
    _derive_l2_memberships,
    _release_orphaned_allocations,
    handle_wiring_changed,
)
from app.services.wiring.upstream import TransientUpstreamError
from herd_common.logging import JSONFormatter
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import (
    DRIVER_RAISED_ERROR,
    NIL_USER,
    SECRET_VALUE,
    TEMPLATE_WITH_SECRET,
    FirstAttemptFails,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    assert_text_stored_nowhere,
    failed_attempt_lines,
    no_retry_backoff,
    read_runs,
    run_input_params,
    utc,
)
from tests._driver_text_cases import MARKER, ServiceLog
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


# Fixed, ordered ids (issue #1209 review): defined_switch_ids is stored sorted, so with
# these SW_L2 < SW_MID < SW_L2_B < SW_L2_C always, and a test that cuts the stored order
# at SW_MID has the same strength on every run.
SW_L2 = "11111111-1111-4111-8111-111111111111"
SW_MID = "22222222-2222-4222-8222-222222222222"
SW_L2_B = "33333333-3333-4333-8333-333333333333"
SW_L2_C = "44444444-4444-4444-8444-444444444444"
SW_L1 = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
OTHER_RES = str(uuid.uuid4())
FABRIC = uuid.uuid4()

TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}


def _create_result(created):
    """A successful create_vlan run whose driver answered `created` (issue #1769); with
    `created` None the answer carries no created key, as a driver written before the key
    existed answers."""
    output = {"result": True}
    if created is not None:
        output["created"] = created
    return {"success": True, "output": output, "error": None, "duration_ms": 5}


def _dev(device_id, ctype, name="d"):
    return {
        "id": device_id,
        "name": name,
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


DEVICES = {
    SW_L2: _dev(SW_L2, "Layer 2 Switch", "L2-A"),
    SW_MID: _dev(SW_MID, "Layer 2 Switch", "L2-MID"),
    SW_L2_B: _dev(SW_L2_B, "Layer 2 Switch", "L2-B"),
    SW_L2_C: _dev(SW_L2_C, "Layer 2 Switch", "L2-C"),
    SW_L1: _dev(SW_L1, "Layer 1 Switch", "L1"),
    DUT1: _dev(DUT1, "Server", "dut1"),
    DUT2: _dev(DUT2, "Server", "dut2"),
}


def _wire(device_a, port_a, device_b, port_b):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": str(uuid.uuid4()),
        "edge_key": None,
    }


# DUT1 - SW_L2 - (trunk) - SW_MID - (trunk) - SW_L2_B - DUT2. Memberships land only
# on the terminal ports of SW_L2 and SW_L2_B; SW_MID is transit-only.
CHAIN_WIRES = [
    _wire(DUT1, "eth0", SW_L2, "0/0/1"),
    _wire(SW_L2, "0/0/9", SW_MID, "0/0/1"),
    _wire(SW_MID, "0/0/2", SW_L2_B, "0/0/9"),
    _wire(SW_L2_B, "0/0/1", DUT2, "eth0"),
]


async def _device_fetch(device_id, client=None):
    return DEVICES.get(str(device_id))


def _recorder(fail=None, fail_on_switch=None, created=None):
    """(execute_fn, calls): calls records (action, device_id, port, vlan_id).

    `fail` fails every call whose action is in the set; `fail_on_switch` restricts the
    failure to calls whose context HERD_device_id matches the given switch id.
    `created` maps a switch id to what its successful create_vlan answers for
    `created` (True, False, or None for no key); a switch it does not name answers
    True, the driver created the VLAN (issue #1769).
    """
    fail = fail or set()
    created = created or {}
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        device_id = context.get("HERD_device_id")
        calls.append((action, device_id, mk.get("port"), mk.get("vlan_id")))
        if action in fail and (fail_on_switch is None or device_id == fail_on_switch):
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        if action == "create_vlan":
            return _create_result(created.get(device_id, True))
        return SUCCESS_RESULT

    return execute_fn, calls


def _reader(fork_wires, device_fetch=_device_fetch, template=TEMPLATE_DATA):
    return StubUpstreamReader(
        devices=device_fetch, templates=always(template), fork_intents=always(fork_wires)
    )


def _patches(execute_fn):
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ]


async def _reconcile(fork_wires, fork_version=1, execute_fn=None, calls=None, **patch_kwargs):
    if execute_fn is None:
        execute_fn, calls = _recorder()
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": fork_version},
            _db_session_factory(),
            reader=_reader(fork_wires, **patch_kwargs),
        )
    return calls


async def _allocation(status="ACTIVE"):
    async with TestSessionLocal() as s:
        rows = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == status)))
            .scalars()
            .all()
        )
        return rows


async def _membership_rows():
    async with TestSessionLocal() as s:
        return (await s.execute(select(L2PortAssignment))).scalars().all()


# --- definition-scope derivation (transit-inclusive) ---


async def test_scope_membership_only_switch():
    """A DUT-to-L2 hop puts the switch in BOTH the membership set and the scope."""
    ctx = StubUpstreamReader(devices=_device_fetch)
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    scope = await _derive_l2_definition_scope(wires, ctx)
    memberships = await _derive_l2_memberships(wires, ctx)
    assert scope == {SW_L2}
    assert memberships == {(SW_L2, "0/0/1")}


async def test_scope_includes_trunk_transit_switches():
    """The chain's transit-only switch is in the scope but contributes no membership:
    the trunk exclusion is correct for membership and deliberately dropped for scope."""
    ctx = StubUpstreamReader(devices=_device_fetch)
    scope = await _derive_l2_definition_scope(CHAIN_WIRES, ctx)
    memberships = await _derive_l2_memberships(CHAIN_WIRES, ctx)
    assert scope == {SW_L2, SW_MID, SW_L2_B}
    assert memberships == {(SW_L2, "0/0/1"), (SW_L2_B, "0/0/1")}
    assert SW_MID not in {sid for sid, _p in memberships}, "transit-only: no membership"


async def test_scope_through_l1_hop_credits_only_l2_side():
    """DUT - L1 - L2: the L1 matrix switch is never in the L2 definition scope."""
    ctx = StubUpstreamReader(devices=_device_fetch)
    wires = [_wire(DUT1, "eth0", SW_L1, "1/0/1"), _wire(SW_L1, "1/0/2", SW_L2, "0/0/1")]
    scope = await _derive_l2_definition_scope(wires, ctx)
    assert scope == {SW_L2}


# --- define on allocation ---


async def test_define_runs_before_first_add_per_switch():
    calls = await _reconcile(CHAIN_WIRES)
    creates = [i for i, c in enumerate(calls) if c[0] == "create_vlan"]
    adds = [i for i, c in enumerate(calls) if c[0] == "add_to_vlan"]
    assert creates, "create_vlan was driven on the allocation's first built membership"
    assert adds, "the memberships were driven"
    assert max(creates) < min(adds), "every create_vlan precedes every add_to_vlan"
    # One definition per scope switch, transit included.
    assert {c[1] for c in calls if c[0] == "create_vlan"} == {SW_L2, SW_MID, SW_L2_B}
    assert len(creates) == 3, "exactly one create_vlan per scope switch"
    # No membership op ever targets the transit-only switch.
    assert not [c for c in calls if c[0] == "add_to_vlan" and c[1] == SW_MID]

    vas = await _allocation()
    assert len(vas) == 1
    va = vas[0]
    assert set(va.switch_device_ids) == {SW_L2, SW_MID, SW_L2_B}, "scope is transit-inclusive"
    assert set(va.defined_switch_ids) == {SW_L2, SW_MID, SW_L2_B}
    # The definition op named the allocated VLAN number.
    assert {c[3] for c in calls if c[0] == "create_vlan"} == {va.vlan_id}


async def test_create_failure_parks_membership_build_and_keeps_allocation():
    """A failed create_vlan fails the dependent membership build on that switch: the
    membership row is the FAILED parking spot (intended ACTIVE, retryable last_error),
    no add_to_vlan is driven there, and the allocation stays ACTIVE for the retry."""
    execute_fn, calls = _recorder(fail={"create_vlan"})
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=calls)
    assert not [c for c in calls if c[0] == "add_to_vlan"], (
        "the dependent add_to_vlan must not run after a create failure"
    )
    rows = await _membership_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "FAILED"
    assert row.intended == "ACTIVE"
    assert row.last_error.startswith("create_vlan failed:"), row.last_error
    assert row.attempts > 0
    vas = await _allocation()
    assert len(vas) == 1, "the allocation is kept ACTIVE (nothing built, retry pending)"


async def test_create_failure_retry_defines_then_joins():
    """The parked build retries through the existing direction-scoped channel: the
    reattempt re-drives create_vlan (still pending in defined_switch_ids) before
    add_to_vlan and lands the membership ACTIVE."""
    from contextlib import ExitStack

    from app.services.wiring_retry_service import reattempt_reservation

    execute_fn, calls = _recorder(fail={"create_vlan"})
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=calls)

    retry_fn, retry_calls = _recorder()
    # The retry's build-intent revalidation (issue #491) reads the fork, so the intended
    # wires must still carry the membership or the reattempt would (correctly) park it.
    with ExitStack() as stack:
        for p in _patches(retry_fn):
            stack.enter_context(p)
        result = await reattempt_reservation(
            RES_ID, _db_session_factory(), reader=_reader([_wire(DUT1, "eth0", SW_L2, "0/0/1")])
        )

    actions = [c[0] for c in retry_calls]
    assert "create_vlan" in actions and "add_to_vlan" in actions
    assert actions.index("create_vlan") < actions.index("add_to_vlan")
    assert result["results"][0]["outcome"] == "reconnected"
    rows = await _membership_rows()
    assert [r.status for r in rows] == ["ACTIVE"]
    vas = await _allocation()
    assert SW_L2 in set(vas[0].defined_switch_ids)


# --- undefine on last-free ---


async def test_delete_on_last_free_per_switch():
    """Releasing the last membership frees the allocation AND undefines the VLAN on
    every switch it was defined on, transit included."""
    await _reconcile(CHAIN_WIRES, fork_version=1)
    calls = await _reconcile([], fork_version=2)

    deletes = [c for c in calls if c[0] == "delete_vlan"]
    assert {c[1] for c in deletes} == {SW_L2, SW_MID, SW_L2_B}, (
        "delete_vlan runs once per defined switch on last-free"
    )
    assert len(deletes) == 3
    removes = [i for i, c in enumerate(calls) if c[0] == "remove_from_vlan"]
    delete_idx = [i for i, c in enumerate(calls) if c[0] == "delete_vlan"]
    assert max(removes) < min(delete_idx), "memberships leave before the definition is deleted"

    assert await _allocation("ACTIVE") == []
    released = await _allocation("RELEASED")
    assert len(released) == 1
    assert released[0].defined_switch_ids == [], "successful deletes clear the defined set"
    assert {c[3] for c in deletes} == {released[0].vlan_id}


async def test_delete_failure_logs_and_continues(caplog):
    """A failed delete_vlan is log-and-continue: the allocation stays RELEASED, no row
    is parked, and the switch stays listed as defined (the accepted bounded lingering)."""
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    execute_fn, calls = _recorder(fail={"delete_vlan"})
    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        await _reconcile([], fork_version=2, execute_fn=execute_fn, calls=calls)

    assert [c[0] for c in calls if c[0] == "delete_vlan"], "the delete was attempted"
    assert await _allocation("ACTIVE") == []
    released = await _allocation("RELEASED")
    assert len(released) == 1, "the allocation stays RELEASED despite the delete failure"
    assert released[0].defined_switch_ids == [SW_L2], "the lingering definition stays listed"
    rows = await _membership_rows()
    assert {r.status for r in rows} == {"RELEASED"}, "no FAILED row is parked for a delete failure"
    assert any("lingers" in rec.message for rec in caplog.records), "the loud log line fired"


def _returning(action, output):
    """An execute_driver_method stub whose `action` ran and returned `output`."""
    _recorded, calls = _recorder()

    def execute_fn(driver_path, called, context, **kwargs):
        answer = _recorded(driver_path, called, context, **kwargs)
        return {**SUCCESS_RESULT, "output": output} if called == action else answer

    return execute_fn, calls


@pytest.mark.parametrize("step", ["login", "create_vlan"])
async def test_a_failed_create_vlan_is_told_by_its_run_and_the_length_of_its_error(step):
    """CFG-SBX-13: the error the driver returned is on the run and on the parked row, and
    the log line of the failed definition names the run and the error's length."""
    execute_fn, calls = _returning(step, {"success": False, "error": MARKER})
    with ServiceLog() as log:
        await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=calls)
    [row] = await _membership_rows()
    assert MARKER in row.last_error
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    [run] = [r for r in runs if r.action == "create_vlan"]
    assert MARKER in run.error
    assert log.holding(MARKER) == []
    told = ("its error has 12 characters", "vlan_definition_failed", "create_vlan")
    [line] = log.telling(*told, level=logging.ERROR)
    assert str(run.id) in line and SW_L2 in line
    assert ("driver login failed" in line) is (step == "login")
    assert log.telling("parked FAILED and retryable", SW_L2, level=logging.ERROR)


@pytest.mark.parametrize("error", [MARKER, None], ids=["its-own-error", "no-error"])
async def test_a_failed_delete_vlan_is_told_by_its_run_and_the_length_of_its_error(error):
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    execute_fn, calls = _returning("delete_vlan", {"success": False, "error": error})
    with ServiceLog() as log:
        await _reconcile([], fork_version=2, execute_fn=execute_fn, calls=calls)
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    [run] = [r for r in runs if r.action == "delete_vlan"]
    assert run.error == (error or "driver reported failure")
    assert log.holding(MARKER) == []
    told = "its error has 12 characters" if error else "driver reported failure"
    [line] = log.telling(told, "vlan_definition_failed", level=logging.ERROR)
    assert str(run.id) in line and SW_L2 in line
    assert log.telling("lingers on the switch", SW_L2, level=logging.ERROR)


async def test_a_definition_that_starts_no_run_is_told_by_the_services_own_reason():
    """A switch that cannot be read as it is: the pinned reason is the service's text, so
    the line holds it whole, and names no run."""
    with ServiceLog() as log:
        await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], template=None)
    [row] = await _membership_rows()
    [line] = log.telling("vlan_definition_failed", SW_L2, level=logging.ERROR)
    assert "template" in row.last_error and row.last_error in line
    assert "run none" in line


async def test_delete_skipped_when_vlan_reallocated_on_fabric(caplog):
    """The reuse race (the #424 supersession rule for definitions): when the VLAN number
    has been re-allocated on the fabric by the time the delete would run, the delete is
    skipped so the newer reservation's definition is never stripped."""
    # Seed our allocation as ACTIVE, defined on SW_L2, with zero ACTIVE memberships.
    async with TestSessionLocal() as s:
        mine = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[SW_L2],
            created_switch_ids=[SW_L2],
            status="ACTIVE",
        )
        s.add(mine)
        await s.commit()
        await s.refresh(mine)
        va_id = mine.id

    # Simulate the interleaving: the winner allocates the same (fabric, vlan) AFTER our
    # row flips RELEASED (the partial-unique index forbids two ACTIVE rows, so this is
    # the only ordering the race can take) and BEFORE the delete runs. The wrapped
    # session factory injects the winner right before the supersession-check session.
    real_factory = _db_session_factory()
    opened = {"n": 0}

    class _HookedCtx:
        def __init__(self):
            self._inner = real_factory()

        async def __aenter__(self):
            opened["n"] += 1
            if opened["n"] == 2:  # session 1: flip RELEASED; session 2: winner check
                async with TestSessionLocal() as s:
                    s.add(
                        VlanAssignment(
                            reservation_id=uuid.UUID(OTHER_RES),
                            fabric_id=FABRIC,
                            vlan_id=100,
                            switch_device_ids=[SW_L2],
                            defined_switch_ids=[],
                            status="ACTIVE",
                        )
                    )
                    await s.commit()
            return await self._inner.__aenter__()

        async def __aexit__(self, *args):
            return await self._inner.__aexit__(*args)

    execute_fn, calls = _recorder()
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
            await _release_orphaned_allocations({va_id}, lambda: _HookedCtx(), _reader([]))

    assert calls == [], "no driver call: the delete is superseded by the re-allocation"
    async with TestSessionLocal() as s:
        mine_after = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.id == va_id))
        ).scalar_one()
    assert mine_after.status == "RELEASED"
    assert any("re-allocated" in rec.message for rec in caplog.records)


# --- supersession judged by CURRENT reachability (issue #1065) ---


def _fabric_map(mapping):
    """A fetch_fabric_id stand-in answering each switch's CURRENT fabric id."""

    async def _fetch(device_id):
        return mapping[str(device_id)]

    return AsyncMock(side_effect=_fetch)


async def _seed_allocation(reservation_id, fabric_id, vlan_id, switches, defined, created=None):
    """An ACTIVE allocation; `created` (the switches HERD's create_vlan created the VLAN
    on, issue #1769) defaults to every switch in `defined`."""
    async with TestSessionLocal() as s:
        row = VlanAssignment(
            reservation_id=uuid.UUID(reservation_id),
            fabric_id=fabric_id,
            vlan_id=vlan_id,
            switch_device_ids=list(switches),
            defined_switch_ids=list(defined),
            created_switch_ids=list(defined if created is None else created),
            status="ACTIVE",
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _release(va_ids, fetch, factory=None):
    """Run _release_orphaned_allocations with the CURRENT-fabric lookup `fetch`."""
    execute_fn, calls = _recorder()
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in _patches(execute_fn)[:-1]:
            stack.enter_context(p)
        stack.enter_context(patch("app.services.vlan_service.fetch_fabric_id", new=fetch))
        await _release_orphaned_allocations(
            set(va_ids), factory or _db_session_factory(), _reader([])
        )
    return calls


async def test_delete_skipped_when_a_cable_joined_the_switch_to_the_winners_component(caplog):
    """Our allocation was made while SW_L2 stood alone (stored fabric F_OLD); a cable
    then joined SW_L2 to SW_MID, re-keying the component to F_NEW, and another
    reservation holds the same number there. The stored ids differ, but SW_L2 now
    reaches the winner, so deleting the VLAN on SW_L2 would strip the winner's
    definition: the delete is superseded."""
    f_old, f_new = uuid.uuid4(), uuid.uuid4()
    mine = await _seed_allocation(RES_ID, f_old, 100, [SW_L2], [SW_L2])
    # The winner sits on SW_MID only; the partial-unique index allows it because the
    # stored fabric ids differ (the limit WIRE-VLAN-2 records).
    await _seed_allocation(OTHER_RES, f_new, 100, [SW_MID], [SW_MID])
    fetch = _fabric_map({SW_L2: f_new, SW_MID: f_new})

    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        calls = await _release([mine], fetch)

    assert calls == [], "no delete_vlan: the number is live in SW_L2's current component"
    released = await _allocation("RELEASED")
    assert [r.id for r in released] == [mine]
    assert released[0].defined_switch_ids == [SW_L2], "the skipped switch stays listed"
    assert any("re-allocated" in rec.message for rec in caplog.records)


async def test_delete_runs_when_the_components_split_after_the_winner_was_allocated():
    """Our allocation and the winner were both made while SW_L2 and SW_L2_B were one
    component (stored fabric F12, ours released before the winner took the number).
    A cable was then removed: SW_L2 is now in F_A, the winner's SW_L2_B in F_B. The
    stored ids still match, but the winner no longer reaches SW_L2, so the delete on
    SW_L2 runs."""
    f12, f_a, f_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine = await _seed_allocation(RES_ID, f12, 100, [SW_L2], [SW_L2])

    # The winner allocates the same (fabric, number) after our row flips RELEASED and
    # before the supersession check, the only order the partial-unique index allows.
    real_factory = _db_session_factory()
    opened = {"n": 0}

    class _HookedCtx:
        def __init__(self):
            self._inner = real_factory()

        async def __aenter__(self):
            opened["n"] += 1
            if opened["n"] == 2:
                await _seed_allocation(OTHER_RES, f12, 100, [SW_L2_B], [SW_L2_B])
            return await self._inner.__aenter__()

        async def __aexit__(self, *args):
            return await self._inner.__aexit__(*args)

    fetch = _fabric_map({SW_L2: f_a, SW_L2_B: f_b})
    calls = await _release([mine], fetch, factory=lambda: _HookedCtx())

    assert [(c[0], c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [
        ("delete_vlan", SW_L2, 100)
    ]
    async with TestSessionLocal() as s:
        after = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.id == mine))
        ).scalar_one()
    assert after.status == "RELEASED"
    assert after.defined_switch_ids == []


async def test_supersession_lookup_failure_skips_the_delete_and_continues(caplog):
    """Fail closed: when a same-number allocation exists and cabling cannot answer the
    current fabric, supersession cannot be ruled out, so no delete runs for that
    allocation (its switch stays listed as defined) and the error is logged. The pass
    continues: the next orphaned allocation, with no same-number rival, is released
    and undefined without asking cabling."""
    from app.services.wiring.upstream import TransientUpstreamError

    f_old, f_other, f_lone = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first = await _seed_allocation(RES_ID, f_old, 100, [SW_L2], [SW_L2])
    await _seed_allocation(OTHER_RES, f_other, 100, [SW_MID], [SW_MID])
    second = await _seed_allocation(RES_ID, f_lone, 200, [SW_L2_B], [SW_L2_B])
    fetch = AsyncMock(
        side_effect=TransientUpstreamError("cabling fabric lookup for device x: upstream 503")
    )

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        calls = await _release([first, second], fetch)

    assert [(c[0], c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [
        ("delete_vlan", SW_L2_B, 200)
    ]
    async with TestSessionLocal() as s:
        rows = {
            r.id: r
            for r in (
                await s.execute(
                    select(VlanAssignment).where(VlanAssignment.id.in_([first, second]))
                )
            )
            .scalars()
            .all()
        }
    assert rows[first].status == "RELEASED"
    assert rows[first].defined_switch_ids == [SW_L2], "the unjudged switch stays listed"
    assert rows[second].status == "RELEASED"
    assert rows[second].defined_switch_ids == []
    skipped = [r for r in caplog.records if getattr(r, "action", None) == "vlan_delete_unjudged"]
    assert len(skipped) == 1
    assert str(first) in skipped[0].getMessage()


async def test_no_same_number_allocation_asks_cabling_nothing():
    """With no other ACTIVE allocation holding the number nothing can supersede the
    delete, so the release never consults cabling (an outage there cannot block it)."""
    mine = await _seed_allocation(RES_ID, uuid.uuid4(), 300, [SW_L2], [SW_L2])
    await _seed_allocation(OTHER_RES, uuid.uuid4(), 301, [SW_L2], [SW_L2])
    fetch = AsyncMock(side_effect=AssertionError("cabling must not be asked"))

    calls = await _release([mine], fetch)

    assert [(c[0], c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [
        ("delete_vlan", SW_L2, 300)
    ]
    fetch.assert_not_awaited()


# --- an upstream read failing inside one allocation's deletes (issue #1209) ---
#
# The invariant: a TransientUpstreamError raised while one orphaned allocation's
# delete_vlan reads its switch or template from inventory never stops the pass from
# handling the allocations after it, and never leaves defined_switch_ids claiming less
# than may be on the hardware (the switches not proven deleted stay listed) or more
# (a switch whose delete succeeded is trimmed). The failing read happens before any
# driver call, so the failing switch's definition is still there.

# The text a failing read carries. It must never reach the log line.
UPSTREAM_TEXT = "inventory answered 500: db password=hunter2 at 10.9.8.7"
UPSTREAM_FAILED_ACTION = "vlan_delete_upstream_failed"


def _inventory_failing_for(failing: set[str], read: str, fork_wires=None):
    """A stub reader for inventory's switch and template reads. For a switch in
    `failing`, the `read` named ("device" or "template") raises TransientUpstreamError
    carrying UPSTREAM_TEXT; every other read answers from DEVICES and TEMPLATE_DATA.
    `fork_wires`, when given, is the fork's intended wiring."""

    async def _device(device_id, client=None):
        if str(device_id) in failing:
            if read == "device":
                raise TransientUpstreamError(UPSTREAM_TEXT)
            return {**DEVICES[str(device_id)], "template_id": "tmpl-unreadable"}
        return DEVICES.get(str(device_id))

    async def _template(template_id, client=None):
        if template_id == "tmpl-unreadable":
            raise TransientUpstreamError(UPSTREAM_TEXT)
        return TEMPLATE_DATA

    return StubUpstreamReader(
        devices=_device,
        templates=_template,
        fork_intents=always(fork_wires) if fork_wires is not None else None,
    )


async def _release_in_order(va_ids, failing, read="device", execute_fn=None, calls=None):
    """Run _release_orphaned_allocations over `va_ids` IN THE ORDER GIVEN (a list: the
    function only iterates its argument, and a set would make "the allocation after
    the failing one" depend on hashing). No allocation here has a same-number rival,
    so cabling must never be asked."""
    if execute_fn is None:
        execute_fn, calls = _recorder()
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
        )
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
        )
        stack.enter_context(
            patch(
                "app.services.vlan_service.fetch_fabric_id",
                new=AsyncMock(side_effect=AssertionError("cabling must not be asked")),
            )
        )
        await _release_orphaned_allocations(
            list(va_ids), _db_session_factory(), _inventory_failing_for(failing, read)
        )
    return calls


async def _allocations_by_id(va_ids):
    async with TestSessionLocal() as s:
        rows = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.id.in_(list(va_ids)))))
            .scalars()
            .all()
        )
    return {r.id: r for r in rows}


def _upstream_failed_records(caplog):
    return [r for r in caplog.records if getattr(r, "action", None) == UPSTREAM_FAILED_ACTION]


def _assert_class_name_only(record):
    """The formatted line names the exception class and carries none of its text."""
    formatted = JSONFormatter("execution").format(record)
    payload = json.loads(formatted)
    assert payload["action"] == "vlan_delete_upstream_failed"
    assert payload["error_class"] == "TransientUpstreamError"
    assert "TransientUpstreamError" in payload["message"]
    for leaked in ("hunter2", "10.9.8.7", "inventory answered"):
        assert leaked not in formatted, f"upstream text {leaked!r} reached the log line"
    return payload


@pytest.mark.parametrize("read", ["device", "template"])
@pytest.mark.parametrize("failing_index", [0, 1, 2])
async def test_release_upstream_failure_skips_only_that_allocation(failing_index, read, caplog):
    """Three orphaned allocations, each defined on its own switch; the switch (or
    template) read of the one at `failing_index` raises. Every other allocation is
    released and its delete runs and trims its switch, before and AFTER the failing
    one; the failing allocation is released with its switch still listed (no driver
    call reached it, so the definition is still there); one line is logged with the
    fixed action and the class name only; the call does not raise."""
    switches = [SW_L2, SW_MID, SW_L2_B]
    vlans = [100, 200, 300]
    ids = [
        await _seed_allocation(RES_ID, uuid.uuid4(), vlan, [sw], [sw])
        for sw, vlan in zip(switches, vlans, strict=True)
    ]
    failing = switches[failing_index]

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        calls = await _release_in_order(ids, {failing}, read)

    expected_deletes = [
        (sw, vlan)
        for i, (sw, vlan) in enumerate(zip(switches, vlans, strict=True))
        if i != failing_index
    ]
    assert [(c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == expected_deletes
    assert failing not in {c[1] for c in calls}, "no driver session opened on the failing switch"
    rows = await _allocations_by_id(ids)
    for i, va_id in enumerate(ids):
        assert rows[va_id].status == "RELEASED"
        expected_defined = [failing] if i == failing_index else []
        assert rows[va_id].defined_switch_ids == expected_defined, (
            f"allocation {i}: defined_switch_ids must list exactly what may still be defined"
        )
    (record,) = _upstream_failed_records(caplog)
    payload = _assert_class_name_only(record)
    assert payload["vlan_assignment_id"] == str(ids[failing_index])
    assert payload["reservation_id"] == RES_ID
    assert payload["vlan_id"] == vlans[failing_index]
    assert payload["switch_ids"] == [failing]
    assert not [r for r in caplog.records if getattr(r, "action", None) == "vlan_delete_unjudged"]


@pytest.mark.parametrize("first_delete", ["succeeds", "fails_at_the_driver"])
async def test_release_upstream_failure_on_a_later_switch_keeps_what_is_not_proven_deleted(
    first_delete, caplog
):
    """A multi-switch allocation defined on [SW_L2, SW_MID, SW_L2_B] (stored order),
    then a single-switch allocation on SW_L2_C. SW_MID's read raises.

    - SW_L2 was handled before the failure: when its delete succeeded it leaves
      defined_switch_ids; when its delete failed at the driver it stays listed (the
      existing delete-failure rule).
    - SW_MID (the failing read) and SW_L2_B (never attempted: the rest of THIS
      allocation's deletes stop at the failure) stay listed.
    - The next allocation is still released and its delete runs."""
    order = [SW_L2, SW_MID, SW_L2_B]
    multi = await _seed_allocation(RES_ID, uuid.uuid4(), 100, order, order)
    after = await _seed_allocation(RES_ID, uuid.uuid4(), 200, [SW_L2_C], [SW_L2_C])
    if first_delete == "succeeds":
        execute_fn, calls = _recorder()
    else:
        execute_fn, calls = _recorder(fail={"delete_vlan"}, fail_on_switch=SW_L2)

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        await _release_in_order([multi, after], {SW_MID}, execute_fn=execute_fn, calls=calls)

    deleted_on = [c[1] for c in calls if c[0] == "delete_vlan"]
    assert SW_MID not in deleted_on and SW_L2_B not in deleted_on
    assert deleted_on[-1] == SW_L2_C, "the next allocation's delete still runs"
    assert set(deleted_on[:-1]) == {SW_L2}
    rows = await _allocations_by_id([multi, after])
    assert rows[multi].status == "RELEASED" and rows[after].status == "RELEASED"
    if first_delete == "succeeds":
        assert rows[multi].defined_switch_ids == [SW_MID, SW_L2_B], (
            "the switch whose delete succeeded is trimmed; the rest stay listed"
        )
    else:
        assert rows[multi].defined_switch_ids == [SW_L2, SW_MID, SW_L2_B]
    assert rows[after].defined_switch_ids == []
    (record,) = _upstream_failed_records(caplog)
    payload = _assert_class_name_only(record)
    assert payload["vlan_assignment_id"] == str(multi)
    assert payload["switch_ids"] == [SW_MID, SW_L2_B], "the switches the deletes did not reach"


async def test_reconcile_release_tail_upstream_failure_still_stamps_the_version(caplog):
    """The same catch through the reconcile's L2 apply tail. Version 1 defines the
    chain's VLAN on SW_L2, SW_MID, SW_L2_B (stored sorted); version 2 drops every wire,
    so the allocation is orphaned and released, and SW_MID's read (transit-only, read
    by nothing else in this delivery) fails at its delete. The switch ids are fixed and
    ordered, so SW_MID always sits in the middle of the stored order: SW_L2's delete
    runs and is trimmed, SW_MID and SW_L2_B (never tried) stay listed. The reconcile
    completes and stamps version 2 (before #1209 the error escaped the apply and nacked
    the reconcile)."""
    from app.models.reservation_wiring_state import ReservationWiringState

    await _reconcile(CHAIN_WIRES, fork_version=1)
    (alloc,) = await _allocation()
    assert alloc.defined_switch_ids == [SW_L2, SW_MID, SW_L2_B], "stored sorted"

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
            await handle_wiring_changed(
                {"reservation_id": RES_ID, "fork_version": 2},
                _db_session_factory(),
                reader=_inventory_failing_for({SW_MID}, "device", fork_wires=[]),
            )

    assert [c[1] for c in calls if c[0] == "delete_vlan"] == [SW_L2]
    (released,) = await _allocation("RELEASED")
    assert released.defined_switch_ids == [SW_MID, SW_L2_B]
    assert {r.status for r in await _membership_rows()} == {"RELEASED"}
    async with TestSessionLocal() as s:
        state = (
            await s.execute(
                select(ReservationWiringState).where(
                    ReservationWiringState.reservation_id == uuid.UUID(RES_ID)
                )
            )
        ).scalar_one()
    assert state.last_applied_fork_version == 2, "the reconcile completed and stamped"
    (record,) = _upstream_failed_records(caplog)
    payload = _assert_class_name_only(record)
    assert payload["switch_ids"] == [SW_MID, SW_L2_B]


async def test_release_does_not_catch_an_exception_other_than_transient_upstream():
    """Control: the catch is no wider than TransientUpstreamError. Any other exception
    from a switch read (here a RuntimeError) still propagates out of the pass; the
    allocation in hand is already RELEASED and keeps its switch listed, and the one
    after it is not reached and stays ACTIVE. A catch widened to Exception fails here."""
    first = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])
    second = await _seed_allocation(RES_ID, uuid.uuid4(), 200, [SW_L2_B], [SW_L2_B])

    async def _device(device_id, client=None):
        raise RuntimeError("not an upstream outage")

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
        )
        with pytest.raises(RuntimeError, match="not an upstream outage"):
            await _release_orphaned_allocations(
                [first, second], _db_session_factory(), StubUpstreamReader(devices=_device)
            )

    assert calls == []
    rows = await _allocations_by_id([first, second])
    assert rows[first].status == "RELEASED"
    assert rows[first].defined_switch_ids == [SW_L2]
    assert (rows[second].status, rows[second].defined_switch_ids) == ("ACTIVE", [SW_L2_B])


# --- a failed switch read is read once per pass (issue #1358) ---


class _CountingInventory:
    """Inventory reads that count every request. While `down` holds a switch id, that
    switch's `read` ("device" or "template") raises TransientUpstreamError carrying
    UPSTREAM_TEXT; set `down` to an empty set to model a recovered inventory."""

    def __init__(self, down: set[str], read: str):
        self.down = set(down)
        self.read = read
        self.device_reads: list[str] = []
        self.template_reads: list[str] = []

    async def device(self, device_id, client=None):
        self.device_reads.append(str(device_id))
        if self.read == "device":
            if str(device_id) in self.down:
                raise TransientUpstreamError(UPSTREAM_TEXT)
            return DEVICES.get(str(device_id))
        # Template mode: every switch has its own template, so reads count per switch.
        return {**DEVICES[str(device_id)], "template_id": f"tmpl-{device_id}"}

    async def template(self, template_id, client=None):
        self.template_reads.append(template_id)
        if template_id.startswith("tmpl-") and template_id[5:] in self.down:
            raise TransientUpstreamError(UPSTREAM_TEXT)
        return TEMPLATE_DATA

    def reads_of(self, switch_id: str) -> int:
        if self.read == "device":
            return self.device_reads.count(switch_id)
        return self.template_reads.count(f"tmpl-{switch_id}")


def _inventory_reader(inventory: _CountingInventory):
    return StubUpstreamReader(devices=inventory.device, templates=inventory.template)


async def _release_pass(va_ids, inventory: _CountingInventory, ctx=None):
    """One release pass over `va_ids` in the order given, on `ctx` (a fresh stub reader
    over `inventory` unless the test passes the one it shares between passes)."""
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
        )
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
        )
        stack.enter_context(
            patch(
                "app.services.vlan_service.fetch_fabric_id",
                new=AsyncMock(side_effect=AssertionError("cabling must not be asked")),
            )
        )
        await _release_orphaned_allocations(
            list(va_ids),
            _db_session_factory(),
            ctx if ctx is not None else _inventory_reader(inventory),
        )
    return calls


@pytest.mark.parametrize("read", ["device", "template"])
@pytest.mark.parametrize("n", [1, 3, 6])
async def test_release_pass_reads_a_failed_switch_once_however_many_allocations(n, read, caplog):
    """n orphaned allocations defined on SW_MID, whose switch (or template) read fails,
    with an allocation on the healthy SW_L2_B placed in the middle of the pass. SW_MID
    is requested exactly once in the pass whatever n is; each of its allocations is
    still released with SW_MID listed and gets its own vlan_delete_upstream_failed line
    (class name only); SW_L2_B is read, its delete runs, and it is trimmed."""
    on_mid = [
        await _seed_allocation(RES_ID, uuid.uuid4(), 100 + i, [SW_MID], [SW_MID]) for i in range(n)
    ]
    healthy = await _seed_allocation(RES_ID, uuid.uuid4(), 900, [SW_L2_B], [SW_L2_B])
    order = on_mid[: n // 2] + [healthy] + on_mid[n // 2 :]
    inventory = _CountingInventory({SW_MID}, read)

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        calls = await _release_pass(order, inventory)

    assert inventory.reads_of(SW_MID) == 1, "one request for the failing switch per pass"
    assert [(c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [(SW_L2_B, 900)]
    assert SW_MID not in {c[1] for c in calls}
    rows = await _allocations_by_id(order)
    for va_id in on_mid:
        assert (rows[va_id].status, rows[va_id].defined_switch_ids) == ("RELEASED", [SW_MID])
    assert (rows[healthy].status, rows[healthy].defined_switch_ids) == ("RELEASED", [])
    records = _upstream_failed_records(caplog)
    assert len(records) == n
    assert sorted(_assert_class_name_only(r)["vlan_assignment_id"] for r in records) == sorted(
        str(v) for v in on_mid
    )
    assert all(_assert_class_name_only(r)["switch_ids"] == [SW_MID] for r in records)


@pytest.mark.parametrize("shared_context", [False, True], ids=["fresh_context", "same_context"])
@pytest.mark.parametrize("read", ["device", "template"])
async def test_next_release_pass_reads_the_failed_switch_again(read, shared_context, caplog):
    """The memory of a failed read ends with its pass: a later pass over another
    allocation on the same switch reads it again, also when both passes run on the
    SAME reader object (one event's apply tails, or one retry tick), and with
    inventory recovered its delete runs and the switch is trimmed."""
    first = [
        await _seed_allocation(RES_ID, uuid.uuid4(), 100 + i, [SW_MID], [SW_MID]) for i in range(2)
    ]
    inventory = _CountingInventory({SW_MID}, read)
    ctx = _inventory_reader(inventory) if shared_context else None
    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        await _release_pass(first, inventory, ctx)
    assert inventory.reads_of(SW_MID) == 1

    later = await _seed_allocation(RES_ID, uuid.uuid4(), 300, [SW_MID], [SW_MID])
    inventory.down = set()
    calls = await _release_pass([later], inventory, ctx)

    assert inventory.reads_of(SW_MID) == 2, "the next pass made a new request"
    assert [(c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [(SW_MID, 300)]
    row = (await _allocations_by_id([later]))[later]
    assert (row.status, row.defined_switch_ids) == ("RELEASED", [])


@pytest.mark.parametrize("read", ["device", "template"])
async def test_release_pass_reads_each_of_two_failing_switches_once(read, caplog):
    """Two failing switches and a healthy one in one pass, interleaved: SW_MID carries
    three allocations, SW_L2_C two, SW_L2_B one. Each failing switch is requested
    exactly once, the healthy one is read and its delete runs, and every allocation on
    a failing switch gets its own line naming only that switch."""
    mid = [
        await _seed_allocation(RES_ID, uuid.uuid4(), 100 + i, [SW_MID], [SW_MID]) for i in range(3)
    ]
    c = [
        await _seed_allocation(RES_ID, uuid.uuid4(), 200 + i, [SW_L2_C], [SW_L2_C])
        for i in range(2)
    ]
    healthy = await _seed_allocation(RES_ID, uuid.uuid4(), 900, [SW_L2_B], [SW_L2_B])
    order = [mid[0], c[0], healthy, mid[1], c[1], mid[2]]
    inventory = _CountingInventory({SW_MID, SW_L2_C}, read)

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        calls = await _release_pass(order, inventory)

    assert (inventory.reads_of(SW_MID), inventory.reads_of(SW_L2_C)) == (1, 1)
    assert inventory.reads_of(SW_L2_B) == 1
    assert [(x[1], x[3]) for x in calls if x[0] == "delete_vlan"] == [(SW_L2_B, 900)]
    rows = await _allocations_by_id(order)
    for va_id, sw in [*((v, SW_MID) for v in mid), *((v, SW_L2_C) for v in c)]:
        assert (rows[va_id].status, rows[va_id].defined_switch_ids) == ("RELEASED", [sw])
    assert rows[healthy].defined_switch_ids == []
    switch_of = {str(v): SW_MID for v in mid} | {str(v): SW_L2_C for v in c}
    records = _upstream_failed_records(caplog)
    assert len(records) == 5
    for r in records:
        payload = _assert_class_name_only(r)
        assert payload["switch_ids"] == [switch_of[payload["vlan_assignment_id"]]]


# --- the lost-race line is only for a lost race (issue #1357 review) ---


async def test_a_held_allocation_logs_no_lost_race_line(caplog):
    """An allocation that still has an ACTIVE membership is not orphaned: the pass
    skips it at the read-only count, before any write, so no lost-race line is logged
    and nothing is driven (that line is only for a write that lost a race)."""
    alloc = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])
    async with TestSessionLocal() as s:
        await _competing_join(s, alloc)
        await s.commit()

    with caplog.at_level(logging.DEBUG, logger="app.services.nats_consumer"):
        calls = await _release_with([alloc])

    assert calls == []
    assert _lost_race_records(caplog) == []
    assert (await _allocations_by_id([alloc]))[alloc].status == "ACTIVE"


async def test_an_allocation_already_released_is_left_with_one_line(caplog):
    """A RELEASED allocation handed to a pass (the retry channels pass allocations of
    settled rows that may be released already): the compare-and-swap matches nothing, one
    INFO line says so, and there is no write and no driver call."""
    from sqlalchemy import update

    alloc = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])
    async with TestSessionLocal() as s:
        await s.execute(
            update(VlanAssignment).where(VlanAssignment.id == alloc).values(status="RELEASED")
        )
        await s.commit()

    with caplog.at_level(logging.DEBUG, logger="app.services.nats_consumer"):
        calls = await _release_with([alloc])

    assert calls == []
    assert len([r for r in caplog.records if str(alloc) in r.getMessage()]) == 1
    assert len(_lost_race_records(caplog)) == 1
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.released_at, row.defined_switch_ids) == ("RELEASED", None, [SW_L2])


# --- idempotency ---


async def test_stale_redelivery_makes_no_driver_calls():
    """Redelivering the same fork_version is a stale no-op: zero driver calls."""
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    assert calls == []


async def test_heal_after_converged_apply_is_a_no_op():
    """A delta-less heal at the next version over an already-converged state drives no
    driver calls: memberships are ACTIVE-gated, the scope is fully defined, and the
    define pre-pass has nothing pending. The whole apply is idempotent."""
    await _reconcile(CHAIN_WIRES, fork_version=1)
    calls = await _reconcile(CHAIN_WIRES, fork_version=2)
    assert calls == [], "a converged heal re-drives nothing (create_vlan included)"
    vas = await _allocation()
    assert len(vas) == 1
    assert set(vas[0].defined_switch_ids) == {SW_L2, SW_MID, SW_L2_B}


# --- _release_orphaned_allocations: no matching ACTIVE row to release ---------


async def test_release_orphaned_allocations_no_active_row_is_a_defensive_no_op():
    """A vlan_assignment_id with zero active memberships but no matching ACTIVE row
    (already released by a racing pass, or a bogus id) is a silent no-op: no driver
    call, no exception, nothing to release."""
    va_id = uuid.uuid4()
    execute_fn, calls = _recorder()
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        await _release_orphaned_allocations({va_id}, _db_session_factory(), _reader([]))

    assert calls == [], "nothing to release: no driver call may fire"


# --- the release is a compare-and-swap; a lost race drives nothing (issue #1357) ---

LOST_RACE_ACTION = "vlan_release_lost_race"


def _racing_release(competitor):
    """A stand-in for vlan_service.release_allocation_if_orphaned that first lets
    `competitor(db, allocation_id)` write and commit on the releaser's own session (a
    concurrent writer landing after the orphan check and before the guarded write),
    then runs the real compare-and-swap."""
    from app.services import vlan_service

    real = vlan_service.release_allocation_if_orphaned

    async def _release(db, allocation_id):
        await competitor(db, allocation_id)
        await db.commit()
        return await real(db, allocation_id)

    return patch("app.services.vlan_service.release_allocation_if_orphaned", new=_release)


def _lost_race_records(caplog):
    return [r for r in caplog.records if getattr(r, "action", None) == LOST_RACE_ACTION]


async def _competing_release(db, allocation_id):
    from sqlalchemy import update

    await db.execute(
        update(VlanAssignment)
        .where(VlanAssignment.id == allocation_id)
        .values(status="RELEASED")
        .execution_options(synchronize_session=False)
    )


async def _competing_join(db, allocation_id):
    db.add(
        L2PortAssignment(
            reservation_id=uuid.UUID(RES_ID),
            vlan_assignment_id=allocation_id,
            switch_device_id=uuid.UUID(SW_L2),
            port="0/0/7",
            intended="ACTIVE",
            status="ACTIVE",
        )
    )


async def _release_with(va_ids, *extra_patches):
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        for p in extra_patches:
            stack.enter_context(p)
        await _release_orphaned_allocations(list(va_ids), _db_session_factory(), _reader([]))
    return calls


async def test_release_lost_to_a_concurrent_release_drives_no_delete(caplog):
    """Another pass releases the allocation after this pass's orphan check: this pass's
    guarded write matches nothing, so it drives no delete_vlan, leaves
    defined_switch_ids to the winner, logs the fixed lost-race action once, and still
    releases the next allocation in its set."""
    lost = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])
    after = await _seed_allocation(RES_ID, uuid.uuid4(), 200, [SW_L2_B], [SW_L2_B])
    raced = {"done": False}

    async def _competitor(db, allocation_id):
        if allocation_id == lost and not raced["done"]:
            raced["done"] = True
            await _competing_release(db, allocation_id)

    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        calls = await _release_with([lost, after], _racing_release(_competitor))

    assert [(c[1], c[3]) for c in calls if c[0] == "delete_vlan"] == [(SW_L2_B, 200)], (
        "only the allocation this pass released is undefined"
    )
    rows = await _allocations_by_id([lost, after])
    assert rows[lost].status == "RELEASED"
    assert rows[lost].defined_switch_ids == [SW_L2], "the loser never trims the winner's list"
    assert rows[after].status == "RELEASED" and rows[after].defined_switch_ids == []
    (record,) = _lost_race_records(caplog)
    assert record.vlan_assignment_id == str(lost)
    assert record.levelno == logging.INFO


async def test_release_lost_to_a_concurrent_join_keeps_the_allocation_active(caplog):
    """A membership joins the allocation as the pass asks about it: the guarded write
    names "no unreleased membership", so it matches nothing, the allocation stays ACTIVE
    with its definitions, and no delete_vlan strips the VLAN the new member uses. An
    allocation its members keep is the ordinary case, so no line is logged."""
    alloc = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])

    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        calls = await _release_with([alloc], _racing_release(_competing_join))

    assert calls == []
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.released_at, row.defined_switch_ids) == ("ACTIVE", None, [SW_L2])
    assert _lost_race_records(caplog) == []


async def test_release_loser_never_touches_a_reallocation_of_the_same_number(caplog):
    """The winner released the allocation and the same reservation was then given a
    NEW allocation with the same number on the same fabric before this pass's guarded
    write ran. The loser's write is keyed to the old row's id, so the new ACTIVE row
    keeps its status and definitions and no delete_vlan runs against it."""
    old = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2], [SW_L2])
    fresh: dict = {}

    async def _competitor(db, allocation_id):
        await _competing_release(db, allocation_id)
        await db.commit()
        row = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[SW_L2],
            created_switch_ids=[SW_L2],
            status="ACTIVE",
        )
        db.add(row)
        await db.flush()
        fresh["id"] = row.id

    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        calls = await _release_with([old], _racing_release(_competitor))

    assert calls == []
    rows = await _allocations_by_id([old, fresh["id"]])
    assert rows[old].status == "RELEASED"
    assert (rows[fresh["id"]].status, rows[fresh["id"]].defined_switch_ids) == (
        "ACTIVE",
        [SW_L2],
    )
    assert len(_lost_race_records(caplog)) == 1


async def test_release_deletes_from_the_row_as_released_not_the_copy_read_before(caplog):
    """A define pass records SW_L2_B on the allocation after this pass's orphan check
    and before its guarded write (the row is still ACTIVE with no member, so the
    release wins). The delete pass works from the row as released, so SW_L2_B is
    undefined too and the trim does not drop it from the list unseen."""
    from sqlalchemy import update

    alloc = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2])

    async def _competing_define(db, allocation_id):
        await db.execute(
            update(VlanAssignment)
            .where(VlanAssignment.id == allocation_id)
            .values(defined_switch_ids=[SW_L2, SW_L2_B], created_switch_ids=[SW_L2, SW_L2_B])
            .execution_options(synchronize_session=False)
        )

    calls = await _release_with([alloc], _racing_release(_competing_define))

    assert sorted(c[1] for c in calls if c[0] == "delete_vlan") == sorted([SW_L2, SW_L2_B])
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.defined_switch_ids) == ("RELEASED", [])


async def test_two_interleaved_release_passes_release_and_undefine_once(caplog):
    """Two release passes over the same orphaned allocation, both past their orphan
    check before either writes (an asyncio barrier holds each at the guarded write):
    exactly one releases it and drives its delete_vlan, the other logs the lost race.
    The row-level proof on a real Postgres is test_vlan_release_cas_live_pg.py."""
    import asyncio

    from app.services import vlan_service

    alloc = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2, SW_L2_B], [SW_L2, SW_L2_B])
    real = vlan_service.release_allocation_if_orphaned
    barrier = asyncio.Barrier(2)
    outcomes: list[bool] = []

    async def _gated(db, allocation_id):
        await barrier.wait()
        won = await real(db, allocation_id)
        outcomes.append(won)
        return won

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(
            patch("app.services.vlan_service.release_allocation_if_orphaned", new=_gated)
        )
        with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
            await asyncio.wait_for(
                asyncio.gather(
                    _release_orphaned_allocations([alloc], _db_session_factory(), _reader([])),
                    _release_orphaned_allocations([alloc], _db_session_factory(), _reader([])),
                ),
                timeout=30,
            )

    assert sorted(outcomes) == [False, True]
    assert sorted(c[1] for c in calls if c[0] == "delete_vlan") == sorted([SW_L2, SW_L2_B]), (
        "one set of deletes, not two"
    )
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.defined_switch_ids) == ("RELEASED", [])
    assert len(_lost_race_records(caplog)) == 1


# --- zero membership delta but the definition SCOPE still changed (issue #442) ---


async def test_scope_grows_with_no_membership_delta_defines_new_transit_switch():
    """A re-wire that inserts a new trunk-transit switch between the same two
    terminal ports produces ZERO membership delta (both terminal memberships are
    unchanged), but the definition scope grows to include the new transit switch,
    which must still get create_vlan even though add_keys/remove_keys/stale_rows are
    all empty."""
    # Version 1: direct trunk, no transit switch in the scope.
    await _reconcile(
        [
            _wire(DUT1, "eth0", SW_L2, "0/0/1"),
            _wire(SW_L2, "0/0/9", SW_L2_B, "0/0/9"),
            _wire(SW_L2_B, "0/0/1", DUT2, "eth0"),
        ],
        fork_version=1,
    )
    before = await _allocation()
    assert len(before) == 1
    assert set(before[0].defined_switch_ids) == {SW_L2, SW_L2_B}

    members_before = {
        (str(r.switch_device_id), r.port) for r in await _membership_rows() if r.status == "ACTIVE"
    }
    assert members_before == {(SW_L2, "0/0/1"), (SW_L2_B, "0/0/1")}

    # Version 2: routed through SW_MID as a transit hop, but the SAME terminal
    # ports on SW_L2 and SW_L2_B, so membership is unchanged.
    execute_fn, calls = _recorder()
    calls_result = await _reconcile(
        [
            _wire(DUT1, "eth0", SW_L2, "0/0/1"),
            _wire(SW_L2, "0/0/9", SW_MID, "0/0/1"),
            _wire(SW_MID, "0/0/2", SW_L2_B, "0/0/9"),
            _wire(SW_L2_B, "0/0/1", DUT2, "eth0"),
        ],
        fork_version=2,
        execute_fn=execute_fn,
        calls=calls,
    )

    members_after = {
        (str(r.switch_device_id), r.port) for r in await _membership_rows() if r.status == "ACTIVE"
    }
    assert members_after == members_before, "the terminal memberships must not change"

    after = await _allocation()
    assert len(after) == 1
    assert after[0].id == before[0].id, "the same allocation is reused, not recreated"
    assert set(after[0].defined_switch_ids) == {SW_L2, SW_MID, SW_L2_B}, (
        "the new transit switch must be added to the definition scope"
    )
    create_vlan_switches = {
        device_id for a, device_id, _p, _v in calls_result if a == "create_vlan"
    }
    assert SW_MID in create_vlan_switches, "the newly-scoped transit switch must be defined"


# --- defined_switch_ids writes are status-guarded and atomic (issue #1413) ---

DEFINE_LOST_ACTION = "vlan_define_lost_to_release"


async def _release_now(allocation_id):
    """Another writer releases the allocation and commits (the release winner)."""
    async with TestSessionLocal() as s:
        await _competing_release(s, allocation_id)
        await s.commit()


def _release_before_recording(on_switch: str):
    """A stand-in for vlan_service.record_allocation_defined that releases the
    allocation, committed, just before the real guarded append for `on_switch`: the
    release lands after the define pass read the row ACTIVE and after its create_vlan."""
    from app.services import vlan_service

    real = vlan_service.record_allocation_defined

    async def _record(db, allocation_id, switch_id, **kwargs):
        if switch_id == on_switch:
            await _release_now(allocation_id)
        return await real(db, allocation_id, switch_id, **kwargs)

    return patch("app.services.vlan_service.record_allocation_defined", new=_record)


async def _define(va_ids, *extra_patches, execute_fn=None, calls=None, fetch=None):
    from app.services.nats_consumer import _define_pending_for_allocations

    if execute_fn is None:
        execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        if fetch is not None:
            stack.enter_context(patch("app.services.vlan_service.fetch_fabric_id", new=fetch))
        for p in extra_patches:
            stack.enter_context(p)
        failures = await _define_pending_for_allocations(
            set(va_ids), _reader([]), _db_session_factory()
        )
    return failures, calls


async def test_a_define_that_lost_to_a_release_is_undone_and_stops_the_allocation(caplog):
    """The allocation is released after the define pass read it ACTIVE, while SW_MID's
    create_vlan ran: SW_MID is not added to the RELEASED row, its create is undone by a
    delete_vlan, SW_L2_B (not yet defined) gets no create, and both are returned as
    failures under the lost-join reason with 0 attempts."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_MID, SW_L2_B], [])

    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        failures, calls = await _define([alloc], _release_before_recording(SW_MID))

    assert [(c[0], c[1]) for c in calls] == [
        ("login", SW_L2),
        ("create_vlan", SW_L2),
        ("logout", SW_L2),
        ("login", SW_MID),
        ("create_vlan", SW_MID),
        ("logout", SW_MID),
        ("login", SW_MID),
        ("delete_vlan", SW_MID),
        ("logout", SW_MID),
    ]
    assert failures == {
        SW_MID: (0, JOIN_LOST_ALLOCATION_RELEASED),
        SW_L2_B: (0, JOIN_LOST_ALLOCATION_RELEASED),
    }
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.defined_switch_ids) == ("RELEASED", [SW_L2]), (
        "only the create recorded before the release is listed"
    )
    # WIRE-STEP-1: the delete is listed before its call, and trimmed once the VLAN is gone.
    assert SW_MID not in (row.created_switch_ids or [])
    (record,) = [r for r in caplog.records if getattr(r, "action", None) == DEFINE_LOST_ACTION]
    assert record.vlan_assignment_id == str(alloc)
    assert record.switch_ids == [SW_MID, SW_L2_B]


async def test_a_define_undo_is_skipped_when_the_number_was_reallocated_in_reach():
    """The undo is judged as a release's own delete is (WIRE-VLAN-11): another ACTIVE
    allocation holding the number in the switch's current component keeps it."""
    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_MID], [])
    rival = await _seed_allocation(OTHER_RES, uuid.uuid4(), 100, [SW_MID], [SW_MID])

    failures, calls = await _define(
        [alloc],
        _release_before_recording(SW_MID),
        fetch=_fabric_map({SW_MID: FABRIC}),
    )

    assert [c[0] for c in calls if c[0] in ("create_vlan", "delete_vlan")] == ["create_vlan"]
    assert set(failures) == {SW_MID}
    rows = await _allocations_by_id([alloc, rival])
    assert (rows[rival].status, rows[rival].defined_switch_ids) == ("ACTIVE", [SW_MID])


@pytest.mark.parametrize(
    "row", [{"status": "ACTIVE"}, {"status": "FAILED", "intended": "RELEASED"}], ids=["in", "owed"]
)
async def test_a_define_undo_is_skipped_where_another_allocation_s_row_has_a_port_in_the_number(
    row,
):
    """The same rule for a row on another allocation of the number, a RELEASED one here:
    cabling is not asked, and the VLAN stays."""
    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_MID], [])
    other = await _seed_allocation(OTHER_RES, uuid.uuid4(), 100, [SW_MID], [SW_MID])
    async with TestSessionLocal() as s:
        await s.execute(
            update(VlanAssignment).where(VlanAssignment.id == other).values(status="RELEASED")
        )
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(OTHER_RES),
                vlan_assignment_id=other,
                switch_device_id=uuid.UUID(SW_MID),
                port="0/0/9",
                **row,
            )
        )
        await s.commit()

    fetch = AsyncMock(side_effect=AssertionError("cabling is not asked"))
    failures, calls = await _define([alloc], _release_before_recording(SW_MID), fetch=fetch)

    assert [c[0] for c in calls if c[0] in ("create_vlan", "delete_vlan")] == ["create_vlan"]
    assert set(failures) == {SW_MID}


async def test_a_define_undo_that_cannot_be_judged_is_skipped_and_logged(caplog):
    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_MID], [])
    await _seed_allocation(OTHER_RES, uuid.uuid4(), 100, [SW_L2_C], [SW_L2_C])

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        failures, calls = await _define(
            [alloc],
            _release_before_recording(SW_MID),
            fetch=AsyncMock(side_effect=TransientUpstreamError("cabling fabric lookup: 503")),
        )

    assert [c[0] for c in calls if c[0] in ("create_vlan", "delete_vlan")] == ["create_vlan"]
    assert set(failures) == {SW_MID}
    (record,) = [
        r for r in caplog.records if getattr(r, "action", None) == "vlan_define_undo_unjudged"
    ]
    assert record.error_class == "TransientUpstreamError"
    # The whole line, so the check is on the error part it means: the class name, never
    # the upstream text ("cabling fabric lookup: 503"). A substring test on "503" over
    # the whole message also matched the random allocation id about once in 140 runs.
    assert record.getMessage() == (
        f"Not undoing create_vlan for VLAN 100 on switch {SW_MID} (allocation {alloc} "
        "released meanwhile): supersession could not be judged (TransientUpstreamError); "
        "the definition lingers"
    ), "class name only"


async def test_a_failed_define_undo_is_logged_and_the_failures_stand(caplog):
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_MID], [])
    execute_fn, calls = _recorder(fail={"delete_vlan"})

    with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
        failures, _ = await _define(
            [alloc], _release_before_recording(SW_MID), execute_fn=execute_fn, calls=calls
        )

    assert ("delete_vlan", SW_MID) in [(c[0], c[1]) for c in calls]
    assert failures == {SW_MID: (0, JOIN_LOST_ALLOCATION_RELEASED)}
    assert any("lingers" in r.getMessage() for r in caplog.records)
    assert (await _allocations_by_id([alloc]))[alloc].created_switch_ids == [SW_MID]


async def test_joins_of_a_switch_whose_define_lost_are_parked_not_driven():
    """Through the shared apply: the add on the switch whose create lost to the release
    is parked with the lost-join reason (no create_vlan prefix); the add on the switch
    recorded before the release finds the allocation RELEASED at its start and is recorded
    under the same reason. Neither is driven (WIRE-L2-9)."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.nats_consumer import _apply_l2_memberships

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_MID], [])
    adds = [
        {"switch_device_id": SW_L2, "port": "0/0/1", "vlan_assignment_id": alloc, "vlan_id": 100},
        {"switch_device_id": SW_MID, "port": "0/0/1", "vlan_assignment_id": alloc, "vlan_id": 100},
    ]
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(_release_before_recording(SW_MID))
        await _apply_l2_memberships(RES_ID, [], adds, _reader([]), _db_session_factory())

    assert [c for c in calls if c[0] in ("add_to_vlan", "remove_from_vlan")] == []
    rows = {(str(r.switch_device_id), r.port): r for r in await _membership_rows()}
    assert set(rows) == {(SW_L2, "0/0/1"), (SW_MID, "0/0/1")}
    for row in rows.values():
        assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "ACTIVE", alloc)
        assert row.last_error == JOIN_LOST_ALLOCATION_RELEASED
    assert rows[(SW_MID, "0/0/1")].attempts == 0
    assert rows[(SW_L2, "0/0/1")].attempts == 1


async def test_record_allocation_defined_appends_once_in_order_while_active():
    from app.services.vlan_service import record_allocation_defined

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_L2_B], [SW_L2_B])
    async with TestSessionLocal() as s:
        assert await record_allocation_defined(s, alloc, SW_L2, created=True) is True
    async with TestSessionLocal() as s:
        assert await record_allocation_defined(s, alloc, SW_L2, created=True) is True
    row = (await _allocations_by_id([alloc]))[alloc]
    assert row.defined_switch_ids == [SW_L2, SW_L2_B]
    assert row.created_switch_ids == [SW_L2, SW_L2_B]


# Every pair of answers two defines of one switch can record, in order (issue #1769):
# the switch is listed defined once either way, and listed created exactly when either
# define reported that it created the VLAN. A later "already present" never removes it.
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("second", [True, False, None])
async def test_record_allocation_defined_only_adds_to_the_created_switches(first, second):
    from app.services.vlan_service import record_allocation_defined

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_L2_B], [SW_L2_B], [])
    async with TestSessionLocal() as s:
        assert await record_allocation_defined(s, alloc, SW_L2, created=first) is True
    if second is not None:
        async with TestSessionLocal() as s:
            assert await record_allocation_defined(s, alloc, SW_L2, created=second) is True
    row = (await _allocations_by_id([alloc]))[alloc]
    assert row.defined_switch_ids == [SW_L2, SW_L2_B]
    assert row.created_switch_ids == ([SW_L2] if first or second else [])


@pytest.mark.parametrize("state", ["RELEASED", "absent"])
async def test_record_allocation_defined_refuses_an_allocation_that_is_not_active(state):
    from app.services.vlan_service import record_allocation_defined

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2], [SW_L2_B])
    target = alloc
    if state == "RELEASED":
        await _release_now(alloc)
    else:
        target = uuid.uuid4()
    async with TestSessionLocal() as s:
        assert await record_allocation_defined(s, target, SW_L2, created=True) is False
    row = (await _allocations_by_id([alloc]))[alloc]
    assert row.defined_switch_ids == [SW_L2_B]
    assert row.created_switch_ids == [SW_L2_B]


async def test_record_allocation_defined_appends_to_the_row_as_it_stands_not_a_stale_copy():
    """A session that already holds a copy of the row from before another define's
    append still keeps that switch: the locked read refreshes the copy."""
    from app.services.vlan_service import record_allocation_defined

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_L2_B], [])
    async with TestSessionLocal() as stale:
        # Held, so the session's weak-referencing identity map keeps the copy.
        copy = await stale.get(VlanAssignment, alloc)
        async with TestSessionLocal() as other:
            assert await record_allocation_defined(other, alloc, SW_L2_B, created=True) is True
        assert copy.defined_switch_ids == [], "the session still holds the copy from before"
        assert await record_allocation_defined(stale, alloc, SW_L2, created=True) is True
    row = (await _allocations_by_id([alloc]))[alloc]
    assert row.defined_switch_ids == [SW_L2, SW_L2_B]
    assert row.created_switch_ids == [SW_L2, SW_L2_B]


async def test_trim_removes_only_the_deleted_switches_from_the_row_as_it_stands():
    from app.services.vlan_service import NumberHold, settle_deletes

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2], [SW_L2, SW_MID])
    async with TestSessionLocal() as stale:
        # Held, so the session's weak-referencing identity map keeps the copy.
        copy = await stale.get(VlanAssignment, alloc)
        async with TestSessionLocal() as other:
            await other.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == alloc)
                .values(
                    status="RELEASED",
                    defined_switch_ids=[SW_L2, SW_MID, SW_L2_B],
                    created_switch_ids=[SW_L2, SW_MID, SW_L2_B],
                )
            )
            await other.commit()
        assert copy.defined_switch_ids == [SW_L2, SW_MID], "the copy from before"
        await settle_deletes(stale, alloc, [SW_L2], NumberHold(None))
    row = (await _allocations_by_id([alloc]))[alloc]
    assert row.defined_switch_ids == [SW_MID, SW_L2_B]
    assert row.created_switch_ids == [SW_MID, SW_L2_B]


async def test_trim_of_an_absent_allocation_is_a_no_op():
    from app.services.vlan_service import NumberHold, settle_deletes

    async with TestSessionLocal() as s:
        await settle_deletes(s, uuid.uuid4(), [SW_L2], NumberHold(None))


async def test_release_trim_keeps_a_switch_listed_after_the_winners_re_read():
    """A switch listed on the released row after the winner re-read it (a writer that
    is not the guarded define, for example a replica still on the code before #1413
    during a rolling deploy) survives the winner's trim: only what it deleted leaves."""
    from app.services import vlan_service

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2], [SW_L2])
    real = vlan_service.find_superseding_allocation

    async def _then_list(db, row, switch_ids, resolver):
        found = await real(db, row, switch_ids, resolver)
        async with TestSessionLocal() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == alloc)
                .values(defined_switch_ids=[SW_L2, SW_L2_B], created_switch_ids=[SW_L2, SW_L2_B])
            )
            await s.commit()
        return found

    calls = await _release_with(
        [alloc], patch("app.services.vlan_service.find_superseding_allocation", new=_then_list)
    )

    assert [(c[0], c[1]) for c in calls if c[0] == "delete_vlan"] == [("delete_vlan", SW_L2)]
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.defined_switch_ids) == ("RELEASED", [SW_L2_B])
    assert row.created_switch_ids == [SW_L2_B]


# --- A VLAN definition op is audited and called exactly (WIRE-DRIVER-5) -----

# The switch as these tests serve it: a password-typed field, so the sandbox's
# password_keys and the row's redaction are both observable.
AUDIT_DEVICES = {
    **DEVICES,
    SW_L2: {**DEVICES[SW_L2], "field_data": {"ip": "10.0.0.1", "password": SECRET_VALUE}},
}
# The context the driver must receive, written out: the password as stored on the
# device, the reservation, and the nil UUID as the acting user.
AUDIT_CONTEXT = {
    "HERD_ip": "10.0.0.1",
    "HERD_password": SECRET_VALUE,
    "HERD_device_id": SW_L2,
    "HERD_device_name": "L2-A",
    "HERD_connection_type": "Layer 2 Switch",
    "HERD_reservation_id": RES_ID,
    "HERD_user_id": "00000000-0000-0000-0000-000000000000",
}


async def _audit_device_fetch(device_id, client=None):
    return AUDIT_DEVICES.get(str(device_id))


AUDIT_PATCHES = {"device_fetch": _audit_device_fetch, "template": TEMPLATE_WITH_SECRET}


# Every keyword the wiring retry passes to the sandbox, written out: no timeout of its
# own, no dry run, no metadata, and no per-attempt dependency install (issue #1495).
WIRING_CALL = {
    "driver_path": "/tmp/driver",
    "context": AUDIT_CONTEXT,
    "port_a": None,
    "port_b": None,
    "timeout": None,
    "dry_run": False,
    "driver_metadata": None,
    "password_keys": {"HERD_password"},
    "install_dependencies": False,
}
# The membership the pass joins (create) or removes (delete), on 0/0/1.
MEMBERSHIP_ACTION = {"create_vlan": "add_to_vlan", "delete_vlan": "remove_from_vlan"}


def _vlan_pass_kwargs(action, vlan_id):
    if action in ("create_vlan", "delete_vlan"):
        return {"vlan_id": vlan_id}
    if action == "add_to_vlan":
        return {"port": "0/0/1", "vlan_id": vlan_id, "tag": "tagged"}
    if action == "remove_from_vlan":
        return {"port": "0/0/1", "vlan_id": vlan_id}
    return None


@pytest.mark.parametrize(
    "op, failing",
    [
        ("create_vlan", "none"),
        ("create_vlan", "none_empty_output"),
        ("create_vlan", "op"),
        ("create_vlan", "login"),
        ("create_vlan", "op_raises"),
        ("create_vlan", "login_raises"),
        ("delete_vlan", "none"),
        ("delete_vlan", "none_empty_output"),
        ("delete_vlan", "op"),
        ("delete_vlan", "login"),
        ("delete_vlan", "op_raises"),
        ("delete_vlan", "login_raises"),
    ],
    ids=[
        "create_succeeds",
        "create_succeeds_empty_output",
        "create_fails",
        "create_login_fails",
        "create_raises",
        "create_login_raises",
        "delete_succeeds",
        "delete_succeeds_empty_output",
        "delete_fails",
        "delete_login_fails",
        "delete_raises",
        "delete_login_raises",
    ],
)
async def test_vlan_definition_op_writes_one_run_matching_its_sandbox_call(op, failing):
    """create_vlan (on the allocation's first membership) and delete_vlan (on its last
    release) each write exactly one run for the definition op itself: the sandbox's
    status, output (an empty one stored as JSON null), and error for the op's last
    attempt, its timestamps around the op's own driver session, the switch, driver,
    reservation, nil user, redacted context, and the VLAN number as its argument. The
    login and logout of the op's own session write no run: the pass's whole run set is
    the op's run plus the membership session's login, membership change, and logout
    (whose logout stores no output for an empty one), and none of those when a failed
    create parks the membership. A login that fails inside the op's session is
    recorded on the op's run as `driver login failed: <error>`, the last attempt's
    error, with no op call. A raise is recorded by its class name,
    `driver raised SandboxCallRaised`, on the op's run and, for a create, on the
    membership it parks, and its message is stored in no row. Every sandbox call of the
    pass carries exactly the wiring retry's keywords."""
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    if op == "delete_vlan":
        await _reconcile(wires, fork_version=1, **AUDIT_PATCHES)
        async with TestSessionLocal() as s:
            await s.execute(delete(ExecutionRun))
            await s.commit()

    failing_step = failing.removesuffix("_raises")

    def fail(args):
        if failing_step == "op":
            return args["action"] == op
        if failing_step == "login" and args["action"] == "login":
            # The op's own session: the first one of a create pass, the one after the
            # membership session (which ends with a logout) of a delete pass.
            ended = any(c.action == "logout" for c in recorder.calls)
            return ended if op == "delete_vlan" else not ended
        return False

    if failing.endswith("_raises"):
        recorder = SandboxRecorder(raises=fail)
    else:
        recorder = SandboxRecorder(fail=fail, empty_output=failing == "none_empty_output")
    with no_retry_backoff():
        await _reconcile(
            wires if op == "create_vlan" else [],
            fork_version=1 if op == "create_vlan" else 2,
            execute_fn=recorder,
            calls=[],
            **AUDIT_PATCHES,
        )

    async with TestSessionLocal() as s:
        vlan_id = (await s.execute(select(VlanAssignment))).scalar_one().vlan_id
    membership = MEMBERSHIP_ACTION[op]
    membership_runs = [("login", None), (membership, "0/0/1"), ("logout", None)]
    parked = op == "create_vlan" and failing_step in ("op", "login")
    all_runs = await read_runs(TestSessionLocal)
    assert sorted((r.action, r.port_a) for r in all_runs) == sorted(
        [(op, None)] + ([] if parked else membership_runs)
    ), "the op's own login and logout write no run, and nothing else does"
    (run,) = [r for r in all_runs if r.action == op]
    assert (
        run.device_id,
        run.driver_id,
        run.driver_sha256,
        run.user_id,
        run.initiator,
        run.retried_by,
        run.reservation_id,
        run.port_a,
        run.port_b,
    ) == (
        uuid.UUID(SW_L2),
        uuid.UUID(DRIVER_ID),
        "sha256abc",
        NIL_USER,
        "wiring",
        None,
        uuid.UUID(RES_ID),
        None,
        None,
    )
    assert run.input_params == run_input_params(AUDIT_CONTEXT, {"vlan_id": vlan_id})
    others = [r for r in all_runs if r.action != op]
    if failing_step == "login":
        assert recorder.of(op) == []
        started, completed = utc(run.started_at), utc(run.completed_at)
        inside = [c for c in recorder.calls if started <= c.at <= completed]
        assert inside and {c.action for c in inside} == {"login"}
        login_error = (
            DRIVER_RAISED_ERROR if inside[-1].raised is not None else inside[-1].result["error"]
        )
        assert (run.status, run.output, run.error) == (
            "FAILED",
            None,
            f"driver login failed: {login_error}",
        )
        assert_runs_audit_calls(others, recorder, audited={membership})
    else:
        assert_runs_audit_calls(
            all_runs, recorder, audited={op, membership}, drops_empty_output={"logout"}
        )
    for call in recorder.calls:
        assert_sandbox_call(
            call,
            **WIRING_CALL,
            action=call.action,
            method_kwargs=_vlan_pass_kwargs(call.action, vlan_id),
        )
    if parked and failing.endswith("_raises"):
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(L2PortAssignment))).scalars().all()
        login = "driver login failed: " if failing_step == "login" else ""
        assert [(r.port, r.status, r.last_error) for r in rows] == [
            ("0/0/1", "FAILED", f"create_vlan failed: {login}{DRIVER_RAISED_ERROR}")
        ]
    await assert_text_stored_nowhere(TestSessionLocal)


# --- the release deletes a VLAN only where HERD created it (issue #1769) -----
#
# The invariant: HERD removes from a switch only what HERD put there. create_vlan's
# answer decides it per switch: `created` true means the VLAN was not there before;
# false, absent, or anything else means it was already there or the driver cannot tell,
# and the VLAN is then left on the switch at release, with its other memberships.


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"success": True, "output": {"created": True}}, True),
        ({"success": True, "output": {"created": True, "output": {"vlan_id": 7}}}, True),
        ({"success": True, "output": {"created": False}}, False),
        ({"success": True, "output": {}}, False),
        ({"success": True, "output": {"result": True}}, False),
        ({"success": True, "output": {"created": None}}, False),
        ({"success": True, "output": {"created": 1}}, False),
        ({"success": True, "output": {"created": "true"}}, False),
        ({"success": True, "output": {"created": "True"}}, False),
        ({"success": True, "output": {"created": [True]}}, False),
        ({"success": True, "output": {"output": {"created": True}}}, False),
        ({"success": True, "output": None}, False),
        ({"success": True, "output": "created"}, False),
        ({"success": True, "output": [True]}, False),
        ({"success": True}, False),
        (None, False),
        ("created", False),
    ],
)
def test_vlan_create_reported_created_reads_only_a_literal_true(result, expected):
    from app.services.execution_service import vlan_create_reported_created

    assert vlan_create_reported_created(result) is expected


# Each switch of the chain answers its create_vlan with one value; the release deletes
# the VLAN on exactly the switches that answered created true, and every other switch
# stays listed as defined and is named in one `vlan_delete_skipped_not_created` line.
@pytest.mark.parametrize(
    "answers",
    [
        {SW_L2: True, SW_MID: True, SW_L2_B: True},
        {SW_L2: False, SW_MID: False, SW_L2_B: False},
        {SW_L2: None, SW_MID: None, SW_L2_B: None},
        {SW_L2: True, SW_MID: False, SW_L2_B: None},
        {SW_L2: False, SW_MID: True, SW_L2_B: False},
        {SW_L2: None, SW_MID: None, SW_L2_B: True},
    ],
    ids=["all_created", "all_present", "all_unknown", "mixed_1", "mixed_2", "mixed_3"],
)
async def test_release_deletes_the_vlan_only_where_create_reported_created(answers, caplog):
    execute_fn, calls = _recorder(created=answers)
    await _reconcile(CHAIN_WIRES, fork_version=1, execute_fn=execute_fn, calls=calls)
    created = sorted(sid for sid, answer in answers.items() if answer is True)
    kept = sorted(sid for sid, answer in answers.items() if answer is not True)
    (active,) = await _allocation("ACTIVE")
    assert active.defined_switch_ids == sorted(answers)
    assert active.created_switch_ids == created

    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        calls = await _reconcile([], fork_version=2)

    assert sorted(c[1] for c in calls if c[0] == "delete_vlan") == created
    (released,) = await _allocation("RELEASED")
    assert released.defined_switch_ids == kept, "a VLAN left in place stays listed"
    assert released.created_switch_ids == []
    skipped = [
        r for r in caplog.records if getattr(r, "action", None) == "vlan_delete_skipped_not_created"
    ]
    if kept:
        (record,) = skipped
        assert record.vlan_assignment_id == str(released.id)
        assert record.switch_ids == kept
    else:
        assert skipped == []
    # The memberships HERD added are removed either way; only the definition is kept.
    assert {r.status for r in await _membership_rows()} == {"RELEASED"}


async def test_a_driver_that_reports_neither_is_never_asked_to_delete():
    """A driver written before the created key existed answers only success: it is
    treated as unable to tell, so the release drives no delete_vlan at all."""
    execute_fn, calls = _recorder(created={SW_L2: None, SW_MID: None, SW_L2_B: None})
    await _reconcile(CHAIN_WIRES, fork_version=1, execute_fn=execute_fn, calls=calls)
    calls = await _reconcile([], fork_version=2)

    assert "remove_from_vlan" in [c[0] for c in calls], "the memberships were removed"
    assert [c for c in calls if c[0] == "delete_vlan"] == []
    (released,) = await _allocation("RELEASED")
    assert released.defined_switch_ids == sorted([SW_L2, SW_MID, SW_L2_B])


@pytest.mark.parametrize("created", [[], [SW_L2]], ids=["not_created", "created"])
async def test_a_release_with_no_switch_herd_created_asks_cabling_nothing(created):
    """Another ACTIVE allocation holds the same number elsewhere, so a release with a
    delete target asks cabling where its switch is now; a release whose switches HERD
    did not create the VLAN on has no target, asks nothing, and deletes nothing."""
    mine = await _seed_allocation(RES_ID, uuid.uuid4(), 100, [SW_L2], [SW_L2], created)
    await _seed_allocation(OTHER_RES, uuid.uuid4(), 100, [SW_L2_C], [SW_L2_C])
    fetch = _fabric_map({SW_L2: uuid.uuid4(), SW_L2_C: uuid.uuid4()})

    calls = await _release([mine], fetch)

    assert [c[1] for c in calls if c[0] == "delete_vlan"] == created
    assert (fetch.await_count > 0) is bool(created)
    row = (await _allocations_by_id([mine]))[mine]
    assert row.status == "RELEASED"
    assert row.defined_switch_ids == ([] if created else [SW_L2])


# The allocation was defined on SW_L2 (HERD created the VLAN there) and SW_MID (the
# VLAN was already there); a cable removed since splits them into components F_CREATED
# and F_PRESENT. Another ACTIVE allocation holds the same number in the component named
# by `winner_in`. Supersession is asked about the delete targets only, so a winner that
# reaches only the switch HERD did not create the VLAN on cannot stop the delete on the
# switch it did: that winner's definition is not on SW_L2.
@pytest.mark.parametrize(
    ("winner_in", "deleted"),
    [("present", [SW_L2]), ("created", []), ("neither", [SW_L2])],
    ids=["reaches_only_the_present_switch", "reaches_the_created_switch", "reaches_neither"],
)
async def test_supersession_is_judged_on_the_delete_targets_only(winner_in, deleted):
    f_created, f_present, f_elsewhere = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    winner_fabric = {"present": f_present, "created": f_created, "neither": f_elsewhere}[winner_in]
    mine = await _seed_allocation(
        RES_ID, uuid.uuid4(), 100, [SW_L2, SW_MID], [SW_L2, SW_MID], [SW_L2]
    )
    await _seed_allocation(OTHER_RES, winner_fabric, 100, [SW_L2_C], [SW_L2_C])
    fetch = _fabric_map({SW_L2: f_created, SW_MID: f_present, SW_L2_C: winner_fabric})

    calls = await _release([mine], fetch)

    assert [c[1] for c in calls if c[0] == "delete_vlan"] == deleted
    row = (await _allocations_by_id([mine]))[mine]
    assert row.status == "RELEASED"
    if deleted:
        assert (row.defined_switch_ids, row.created_switch_ids) == ([SW_MID], [])
    else:
        assert (row.defined_switch_ids, row.created_switch_ids) == ([SW_L2, SW_MID], [SW_L2])


async def test_a_redelivered_define_does_not_turn_already_present_into_created():
    """The first define of SW_L2 found the VLAN present. A later pass over the same
    allocation (a redelivery, a heal, a retry), whose driver would now answer created
    true, drives no second create_vlan on SW_L2, since it is already defined, so the
    record stays "present" and the release leaves the VLAN on SW_L2."""
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    execute_fn, calls = _recorder(created={SW_L2: False})
    await _reconcile(wires, fork_version=1, execute_fn=execute_fn, calls=calls)
    (row,) = await _allocation("ACTIVE")

    execute_fn, again = _recorder(created={SW_L2: True})
    failures, again = await _define([row.id], execute_fn=execute_fn, calls=again)
    healed = await _reconcile(wires, fork_version=2, execute_fn=execute_fn, calls=again)

    assert failures == {}
    assert [c for c in healed if c[0] == "create_vlan"] == []
    (row,) = await _allocation("ACTIVE")
    assert (row.defined_switch_ids, row.created_switch_ids) == ([SW_L2], [])

    released = await _reconcile([], fork_version=3)
    assert [c for c in released if c[0] == "delete_vlan"] == []
    assert ("remove_from_vlan", SW_L2, "0/0/1") in [(c[0], c[1], c[2]) for c in released]


@pytest.mark.parametrize("answer", [False, None], ids=["present", "unknown"])
async def test_a_define_that_lost_to_a_release_leaves_a_vlan_it_did_not_create(answer, caplog):
    """The define of SW_MID lost to the release after its create_vlan answered that the
    VLAN was already there (or could not tell): nothing is undone on SW_MID, one line
    says so, and the joins are parked as for any define that lost."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    alloc = await _seed_allocation(RES_ID, FABRIC, 100, [SW_L2, SW_MID, SW_L2_B], [])
    execute_fn, calls = _recorder(created={SW_MID: answer})
    fetch = AsyncMock(return_value=FABRIC)

    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        failures, calls = await _define(
            [alloc],
            _release_before_recording(SW_MID),
            execute_fn=execute_fn,
            calls=calls,
            fetch=fetch,
        )

    assert [(c[0], c[1]) for c in calls if c[0] in ("create_vlan", "delete_vlan")] == [
        ("create_vlan", SW_L2),
        ("create_vlan", SW_MID),
    ]
    assert fetch.await_count == 0, "no supersession question for a create HERD did not make"
    assert failures == {
        SW_MID: (0, JOIN_LOST_ALLOCATION_RELEASED),
        SW_L2_B: (0, JOIN_LOST_ALLOCATION_RELEASED),
    }
    (record,) = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "vlan_define_undo_skipped_not_created"
    ]
    assert record.vlan_assignment_id == str(alloc)
    assert SW_MID in record.getMessage()
    row = (await _allocations_by_id([alloc]))[alloc]
    assert (row.status, row.defined_switch_ids, row.created_switch_ids) == (
        "RELEASED",
        [SW_L2],
        [SW_L2],
    )


def _create_retried_after(first: str):
    """(execute_fn, calls): every call succeeds, except SW_L2's first create_vlan, which
    answers `first`: a sandbox timeout, a driver result reporting failure, or (`none`)
    a direct `created: false`. SW_L2's next create_vlan answers `created: false`, the
    answer a retry gets once the first attempt's VLAN is on the switch (issue #1791)."""
    calls = []
    failures = {
        "timeout": {
            "success": False,
            "output": None,
            "error": "Execution timed out after 30s",
            "duration_ms": 1,
        },
        "reported": {
            "success": True,
            "output": {"success": False, "error": "commit refused"},
            "error": None,
            "duration_ms": 1,
        },
    }

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        device_id = context.get("HERD_device_id")
        calls.append((action, device_id, mk.get("port"), mk.get("vlan_id")))
        if action != "create_vlan":
            return SUCCESS_RESULT
        creates = [c for c in calls if c[0] == "create_vlan" and c[1] == device_id]
        if device_id == SW_L2 and len(creates) == 1 and first in failures:
            return failures[first]
        return _create_result(False)

    return execute_fn, calls


@pytest.mark.parametrize(
    ("first", "failed_lines"),
    [("timeout", [1]), ("reported", [1]), ("none", [])],
    ids=["first_attempt_timed_out", "first_attempt_reported_failure", "first_answer"],
)
async def test_a_create_vlan_answered_on_a_retry_is_told_apart_by_its_failed_attempt_line(
    first, failed_lines, caplog
):
    """The reproduction (issue #1791): SW_L2's first create_vlan attempt returns failure
    without raising (it may have created the VLAN), and the in-line retry answers
    `created: false`. The run records only that last answer, and the switch is recorded
    as defined and not created, exactly as for a VLAN that was already there; the
    `wiring_driver_call_failed` WARNING for attempt 1 on SW_L2 is what tells the two
    apart, logged inside that run's window, and a create_vlan answered on its first
    attempt logs none."""
    execute_fn, calls = _create_retried_after(first)
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    with no_retry_backoff(), caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        await _reconcile(wires, fork_version=1, execute_fn=execute_fn, calls=calls)

    creates = [c for c in calls if c[0] == "create_vlan"]
    assert len(creates) == 1 + len(failed_lines)
    (row,) = await _allocation("ACTIVE")
    assert (row.defined_switch_ids, row.created_switch_ids) == ([SW_L2], [])
    (run,) = [r for r in await read_runs(TestSessionLocal) if r.action == "create_vlan"]
    assert (run.status, json.loads(run.output)) == ("SUCCESS", {"result": True, "created": False})

    failed = [
        r
        for r in caplog.records
        if r.name == "app.services.nats_consumer"
        and getattr(r, "action", None) == "wiring_driver_call_failed"
    ]
    assert [(r.levelno, r.driver_action, r.device_id, r.attempt) for r in failed] == [
        (logging.WARNING, "create_vlan", SW_L2, n) for n in failed_lines
    ]
    assert [r.getMessage() for r in failed] == [
        f"Wiring driver call create_vlan on device {SW_L2} returned failure on attempt {n} of 3"
        for n in failed_lines
    ]
    # The line falls inside the run's window, which is how an operator ties it to the
    # run (docs/TROUBLESHOOTING.md, `vlan_delete_skipped_not_created`).
    window = (utc(run.started_at).timestamp(), utc(run.completed_at).timestamp())
    assert all(window[0] <= r.created <= window[1] for r in failed)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.services.nats_consumer"):
        released = await _reconcile([], fork_version=2)
    assert [c for c in released if c[0] == "delete_vlan"] == []
    (skipped,) = [
        r for r in caplog.records if getattr(r, "action", None) == "vlan_delete_skipped_not_created"
    ]
    assert skipped.switch_ids == [SW_L2]


async def test_each_failed_definition_attempt_line_names_the_switch_the_call_ran_on(caplog):
    """WIRE-DRIVER-10 through the VLAN definition path: the chain defines the VLAN on
    both member switches and the transit-only SW_MID, and the release deletes it from
    all three, every driver call failing once and succeeding on its retry. Each failed
    attempt, the definition session's login, create_vlan or delete_vlan, and logout
    included, logs one `wiring_driver_call_failed` line whose device id is the id of
    the switch the call ran on."""
    inner, _calls = _recorder()
    sandbox = FirstAttemptFails(inner)
    with (
        no_retry_backoff(),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        await _reconcile(CHAIN_WIRES, fork_version=1, execute_fn=sandbox, calls=[])
        await _reconcile([], fork_version=2, execute_fn=sandbox, calls=[])

    switches = (SW_L2, SW_MID, SW_L2_B)
    for op in ("create_vlan", "delete_vlan"):
        assert sorted(s for action, s in sandbox.failed if action == op) == sorted(switches)
    assert {s for action, s in sandbox.failed if action in ("login", "logout")} == set(switches)
    assert failed_attempt_lines(caplog.records) == [
        (action, switch, 1) for action, switch in sandbox.failed
    ]
    assert len(await _allocation("RELEASED")) == 1
