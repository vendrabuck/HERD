"""Consumer tests for the L2 layered membership reconcile (ADR 0009 phase 4, issue #416).

Covers the option-C membership derivation (a hop terminating on a Layer 2 Switch joins
that port; an inter-switch trunk contributes nothing; a hop reaching an L2 switch THROUGH
an L1 switch joins only the L2 side), the full-reconcile move-a-port case, the
allocation lifecycle coupling (first membership allocates, last release frees the VLAN),
and result-gated ledger writes, all driven through handle_wiring_changed with an
in-memory SQLite DB and a mocked sandbox, the pattern the L1 wiring_changed tests use.
"""

import logging
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import (
    WIRING_UNRESOLVABLE_REASON,
    _apply_l2_memberships,
    _derive_l2_memberships,
    handle_wiring_changed,
)
from sqlalchemy import delete, select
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
)
from tests._ledger_live_key_index import drop_live_key_indexes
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


SW_L2 = str(uuid.uuid4())
SW_L2_B = str(uuid.uuid4())
SW_L1 = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
FABRIC = uuid.uuid4()

TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}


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
    SW_L2_B: _dev(SW_L2_B, "Layer 2 Switch", "L2-B"),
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


async def _device_fetch(device_id, client=None):
    return DEVICES.get(str(device_id))


def _l2_recorder(fail=None):
    """(execute_fn, calls): calls records (action, port, vlan_id). `fail` fails matches.

    `fail` is a set of (action, port) tuples whose sandbox op returns success=False.
    """
    fail = fail or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        port = mk.get("port")
        vlan_id = mk.get("vlan_id")
        calls.append((action, port, vlan_id))
        if (action, port) in fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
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
        execute_fn, calls = _l2_recorder()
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


async def _active_memberships():
    async with TestSessionLocal() as s:
        rows = (
            (await s.execute(select(L2PortAssignment).where(L2PortAssignment.status == "ACTIVE")))
            .scalars()
            .all()
        )
        return {(str(r.switch_device_id), r.port): r.vlan_assignment_id for r in rows}


# --- derivation (option C) ---


async def test_derive_dut_to_l2_joins_switch_port():
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l2_memberships([_wire(DUT1, "eth0", SW_L2, "0/0/1")], ctx)
    assert m == {(SW_L2, "0/0/1")}


async def test_derive_l2_to_l2_trunk_contributes_nothing():
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l2_memberships([_wire(SW_L2, "0/0/9", SW_L2_B, "0/0/9")], ctx)
    assert m == set(), "an inter-switch trunk is assumed provisioned, no membership"


async def test_derive_through_l1_joins_only_l2_side():
    """DUT - L1 - L2: two hops; only the L2-side terminal port joins."""
    wires = [_wire(DUT1, "eth0", SW_L1, "1/0/1"), _wire(SW_L1, "1/0/2", SW_L2, "0/0/1")]
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l2_memberships(wires, ctx)
    assert m == {(SW_L2, "0/0/1")}


async def test_derive_dedups_shared_membership():
    """Two hops implying the same (switch, port) collapse to one membership; the full
    reconcile diffs the SET, so releasing one hop cannot remove a still-implied member."""
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth1", SW_L2, "0/0/1")]
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l2_memberships(wires, ctx)
    assert m == {(SW_L2, "0/0/1")}


# --- reconcile through handle_wiring_changed ---


async def test_reconcile_joins_member_and_allocates_vlan():
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")])
    actions = [(a, p) for a, p, _v in calls]
    assert ("add_to_vlan", "0/0/1") in actions
    active = await _active_memberships()
    assert (SW_L2, "0/0/1") in active
    async with TestSessionLocal() as s:
        vas = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE")))
            .scalars()
            .all()
        )
    assert len(vas) == 1, "the fabric's VLAN was allocated on the first membership"


async def test_reconcile_move_a_port_moves_membership_same_vlan():
    """Re-wire the DUT to a different port on the same switch: old port out, new in, same VLAN."""
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    active1 = await _active_memberships()
    vlan_before = active1[(SW_L2, "0/0/1")]

    calls = await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/2")], fork_version=2)
    actions = [(a, p) for a, p, _v in calls]
    assert ("remove_from_vlan", "0/0/1") in actions
    assert ("add_to_vlan", "0/0/2") in actions

    active2 = await _active_memberships()
    assert (SW_L2, "0/0/1") not in active2, "old port left the VLAN"
    assert (SW_L2, "0/0/2") in active2, "new port joined the VLAN"
    assert active2[(SW_L2, "0/0/2")] == vlan_before, "same fabric allocation reused"


async def test_reconcile_last_release_frees_allocation():
    """Removing the last membership frees the fabric's VLAN allocation (Decision 4)."""
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    # A save that drops the connection: intended set empty -> the membership leaves.
    await _reconcile([], fork_version=2)
    active = await _active_memberships()
    assert active == {}
    async with TestSessionLocal() as s:
        active_vas = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE")))
            .scalars()
            .all()
        )
    assert active_vas == [], "the allocation was released when its last member left"


async def test_reconcile_move_within_fabric_keeps_allocation():
    """A port move (remove + add in one reconcile) must NOT free the allocation mid-pass."""
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], fork_version=1)
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/2")], fork_version=2)
    async with TestSessionLocal() as s:
        active_vas = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE")))
            .scalars()
            .all()
        )
    assert len(active_vas) == 1, "the fabric keeps its allocation across a port move"


# --- result gating ---


async def test_reconcile_failed_add_lands_failed_not_active():
    execute_fn, calls = _l2_recorder(fail={("add_to_vlan", "0/0/1")})
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=calls)
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    active = await _active_memberships()
    assert active == {}, "a driver-reported failure never records an ACTIVE membership"


async def test_each_failed_l2_attempt_line_names_the_switch_the_call_ran_on(caplog):
    """WIRE-DRIVER-10 through the L2 path: a join on each of two switches, every driver
    call failing once and succeeding on its retry. Each failed attempt, the VLAN
    definition's login, create_vlan, and logout and the membership session's login,
    add_to_vlan, and logout on each switch, logs one `wiring_driver_call_failed` line
    whose device id is the id of the switch the call ran on, and both ports join."""
    inner, _calls = _l2_recorder()
    sandbox = FirstAttemptFails(inner)
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2_B, "0/0/1")]
    with (
        no_retry_backoff(),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        await _reconcile(wires, execute_fn=sandbox, calls=[])

    per_switch = ["login", "create_vlan", "logout", "login", "add_to_vlan", "logout"]
    assert sorted(sandbox.failed) == sorted(
        (action, switch) for switch in (SW_L2, SW_L2_B) for action in per_switch
    )
    assert failed_attempt_lines(caplog.records) == [
        (action, switch, 1) for action, switch in sandbox.failed
    ]
    assert set(await _active_memberships()) == {(SW_L2, "0/0/1"), (SW_L2_B, "0/0/1")}


async def test_reconcile_present_key_falsy_result_is_failure():
    """A driver returning success=False (transport ok) is a failure (issue #393)."""

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "add_to_vlan":
            # transport succeeded, driver reported failure in the payload
            return {"success": True, "output": {"success": False}, "error": None, "duration_ms": 1}
        return SUCCESS_RESULT

    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=[])
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    assert [r.status for r in rows] == ["FAILED"]


async def test_reconcile_bare_data_output_stays_success():
    """A driver returning bare data (no success key in the output) is a success: the
    absent-key rule of driver_result_failed, the L2 twin of the L3 pin (issue #393)."""

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "add_to_vlan":
            # Bare-data output: no "success" key at all. Must stay a success.
            return {"success": True, "output": {"vlan": 123}, "error": None, "duration_ms": 1}
        return SUCCESS_RESULT

    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=[])
    assert (SW_L2, "0/0/1") in await _active_memberships()


# --- allocation grouping by fabric (re-expressed from the retired legacy pins
# --- test_assign_vlans_groups_switches_by_fabric and
# --- test_assign_vlans_uses_fallback_when_fabric_lookup_fails) ---


async def _reconcile_with_fabric(fork_wires, fabric_fetch, res_id=RES_ID, fork_version=1):
    from contextlib import ExitStack

    execute_fn, calls = _l2_recorder()
    patches = _patches(execute_fn)[:-1] + [
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(side_effect=fabric_fetch))
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": res_id, "fork_version": fork_version},
            _db_session_factory(),
            reader=_reader(fork_wires),
        )
    return calls


async def test_allocation_groups_switches_by_fabric():
    """Two L2 switches in DIFFERENT fabrics get one allocation each; memberships key on
    their own fabric's allocation."""
    fabric_a, fabric_b = uuid.uuid4(), uuid.uuid4()
    fabric_of = {SW_L2: fabric_a, SW_L2_B: fabric_b}

    async def fabric_fetch(switch_id):
        return fabric_of[str(switch_id)]

    await _reconcile_with_fabric(
        [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2_B, "0/0/2")],
        fabric_fetch,
    )

    async with TestSessionLocal() as s:
        allocations = (await s.execute(select(VlanAssignment))).scalars().all()
    assert {a.fabric_id for a in allocations} == {fabric_a, fabric_b}
    memberships = await _active_memberships()
    alloc_by_fabric = {a.fabric_id: a.id for a in allocations}
    assert memberships[(SW_L2, "0/0/1")] == alloc_by_fabric[fabric_a]
    assert memberships[(SW_L2_B, "0/0/2")] == alloc_by_fabric[fabric_b]


async def test_allocation_shares_one_vlan_within_a_fabric():
    """Two L2 switches in the SAME fabric share one allocation (one VLAN number)."""

    async def fabric_fetch(switch_id):
        return FABRIC

    await _reconcile_with_fabric(
        [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2_B, "0/0/2")],
        fabric_fetch,
    )

    async with TestSessionLocal() as s:
        allocations = (await s.execute(select(VlanAssignment))).scalars().all()
    assert len(allocations) == 1
    memberships = await _active_memberships()
    assert set(memberships.values()) == {allocations[0].id}


async def test_allocation_fails_closed_when_fabric_lookup_fails():
    """A switch whose fabric cannot be determined allocates NOTHING (issue #1003,
    decision d). The real fetch_fabric_id runs against a cabling that answers 503:
    the failure propagates as TransientUpstreamError so the consumer NAKs and
    retries, no stand-in fabric is invented, no membership is recorded, and no
    add_to_vlan or create_vlan reaches the driver."""
    from contextlib import ExitStack
    from unittest.mock import MagicMock

    from app.services.wiring.upstream import TransientUpstreamError

    class _Cabling503:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 503
            return resp

    execute_fn, calls = _l2_recorder()
    patches = _patches(execute_fn)[:-1] + [
        patch("app.services.vlan_service.httpx.AsyncClient", new=lambda *a, **kw: _Cabling503())
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError, match="upstream 503"):
            await handle_wiring_changed(
                {"reservation_id": RES_ID, "fork_version": 1},
                _db_session_factory(),
                reader=_reader([_wire(DUT1, "eth0", SW_L2, "0/0/1")]),
            )

    assert [c for c in calls if c[0] in ("add_to_vlan", "create_vlan")] == []
    async with TestSessionLocal() as s:
        assert (await s.execute(select(VlanAssignment))).scalars().all() == []
        assert (await s.execute(select(L2PortAssignment))).scalars().all() == []


def _colliding_res_id(target_vlan: int, exclude: str) -> str:
    from app.services.vlan_service import _derive_vlan_id

    for i in range(1, 200000):
        candidate = str(uuid.UUID(int=i))
        if candidate != exclude and _derive_vlan_id(candidate) == target_vlan:
            return candidate
    raise AssertionError("no colliding reservation id found")


async def test_cable_change_between_two_reservations_joins_keeps_numbers_distinct():
    """Issue #1003 sequence 2 through the consumer: reservation 1 joins SW_L2 while
    cabling answers fabric F1; an admin cable change then re-keys the component to F2
    and puts SW_L2_B in it; reservation 2, whose preferred number equals
    reservation 1's, joins SW_L2_B. The two live allocations sit in one component, so
    their numbers must differ even though their stored fabric ids do not match."""
    from app.services.vlan_service import _derive_vlan_id

    f1, f2 = uuid.uuid4(), uuid.uuid4()
    res2 = _colliding_res_id(_derive_vlan_id(RES_ID), RES_ID)

    async def before(switch_id):
        return f1

    async def after(switch_id):
        return f2

    await _reconcile_with_fabric([_wire(DUT1, "eth0", SW_L2, "0/0/1")], before)
    await _reconcile_with_fabric([_wire(DUT2, "eth0", SW_L2_B, "0/0/2")], after, res_id=res2)

    async with TestSessionLocal() as s:
        allocations = (await s.execute(select(VlanAssignment))).scalars().all()
    by_res = {str(a.reservation_id): a for a in allocations}
    assert set(by_res) == {RES_ID, res2}
    assert by_res[RES_ID].fabric_id == f1 and by_res[res2].fabric_id == f2
    assert by_res[RES_ID].vlan_id == _derive_vlan_id(RES_ID)
    assert by_res[res2].vlan_id != by_res[RES_ID].vlan_id


async def test_cable_change_keeps_one_allocation_and_scope_for_one_reservation():
    """Issue #1003 for one reservation: after a cable change re-keys its component,
    a later join on a newly reachable switch reuses the reservation's existing
    allocation (one number per component), and the scope refresh maps both switches
    onto it instead of emptying the scope against the stale stored fabric id."""
    f1, f2 = uuid.uuid4(), uuid.uuid4()

    async def before(switch_id):
        return f1

    async def after(switch_id):
        return f2

    await _reconcile_with_fabric([_wire(DUT1, "eth0", SW_L2, "0/0/1")], before)
    await _reconcile_with_fabric(
        [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2_B, "0/0/2")],
        after,
        fork_version=2,
    )

    async with TestSessionLocal() as s:
        allocations = (await s.execute(select(VlanAssignment))).scalars().all()
    assert len(allocations) == 1
    assert allocations[0].fabric_id == f1
    assert set(allocations[0].switch_device_ids) == {SW_L2, SW_L2_B}
    memberships = await _active_memberships()
    assert memberships[(SW_L2, "0/0/1")] == allocations[0].id
    assert memberships[(SW_L2_B, "0/0/2")] == allocations[0].id


# --- Stale-intent settlement in the full reconcile (issue #491) ---


async def _seed_alloc(vlan_id=100):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        return va.id


async def _seed_l2_failed(port, va_id, *, intended="ACTIVE", attempts=2, err="boom"):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(RES_ID),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(SW_L2),
            port=port,
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _l2_rows(status=None):
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    return [r for r in rows if status is None or r.status == status]


async def test_reconcile_settles_stale_failed_join_through_remove():
    """A FAILED intended-ACTIVE membership whose (switch, port) left the intended set
    rides the remove path: remove_from_vlan drives with the row's recorded VLAN and the
    row lands RELEASED (issue #491)."""
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/7", va)
    calls = await _reconcile([])

    assert ("remove_from_vlan", "0/0/7", 100) in calls
    assert not any(a == "add_to_vlan" for a, _p, _v in calls), "a stale join must never be rebuilt"
    released = await _l2_rows("RELEASED")
    assert [r.id for r in released] == [rid], "the same row settled RELEASED in place"
    assert await _l2_rows("FAILED") == []


@pytest.mark.parametrize("held", [True, False])
async def test_a_wiring_change_keeps_a_number_another_reservation_holds_on_the_port(held):
    """Functional, issue #2092, through handle_wiring_changed: two stale joins of this
    reservation on a RELEASED allocation holding 300, on ports 0/0/7 and 0/0/8 (a lost
    join and an ordinary failed build). With another reservation's ACTIVE membership on
    0/0/7 sitting on its ACTIVE allocation holding 300, only 0/0/8 is removed from 300;
    both stale rows end RELEASED, and the other reservation's rows are unchanged."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    async with TestSessionLocal() as s:
        released = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=300,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            status="RELEASED",
        )
        s.add(released)
        await s.commit()
        released_id = released.id
    lost = await _seed_l2_failed("0/0/7", released_id, err=JOIN_LOST_ALLOCATION_RELEASED)
    ordinary = await _seed_l2_failed("0/0/8", released_id)
    other = uuid.uuid4()
    if held:
        async with TestSessionLocal() as s:
            holder_alloc = VlanAssignment(
                reservation_id=other,
                fabric_id=FABRIC,
                vlan_id=300,
                switch_device_ids=[SW_L2],
                defined_switch_ids=[SW_L2],
                status="ACTIVE",
            )
            s.add(holder_alloc)
            await s.flush()
            s.add(
                L2PortAssignment(
                    reservation_id=other,
                    vlan_assignment_id=holder_alloc.id,
                    switch_device_id=uuid.UUID(SW_L2),
                    port="0/0/7",
                    status="ACTIVE",
                    intended="ACTIVE",
                )
            )
            await s.commit()

    async def _others():
        async with TestSessionLocal() as s:
            allocations = (
                await s.execute(
                    select(VlanAssignment.id, VlanAssignment.status, VlanAssignment.vlan_id).where(
                        VlanAssignment.reservation_id == other
                    )
                )
            ).all()
            memberships = (
                await s.execute(
                    select(
                        L2PortAssignment.id, L2PortAssignment.status, L2PortAssignment.port
                    ).where(L2PortAssignment.reservation_id == other)
                )
            ).all()
        return sorted(allocations), sorted(memberships)

    before = await _others()
    calls = await _reconcile([])

    removes = sorted((p, v) for a, p, v in calls if a == "remove_from_vlan")
    expected = [("0/0/8", 300)] if held else [("0/0/7", 300), ("0/0/8", 300)]
    assert removes == expected
    assert not any(a == "add_to_vlan" for a, _p, _v in calls)
    by_id = {r.id: r for r in await _l2_rows()}
    assert (by_id[lost].status, by_id[ordinary].status) == ("RELEASED", "RELEASED")
    assert await _others() == before


async def test_reconcile_still_rebuilds_failed_join_that_is_still_intended():
    """The asymmetry pin (issue #491): the remove diff is widened with FAILED
    intended-ACTIVE rows, but the ADD diff keeps comparing intended against ACTIVE rows
    only, so a failed join whose port is STILL intended is rebuilt, never removed."""
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", va)
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")])

    actions = [(a, p) for a, p, _v in calls]
    assert ("add_to_vlan", "0/0/1") in actions
    assert ("remove_from_vlan", "0/0/1") not in actions
    active = await _l2_rows("ACTIVE")
    assert [r.id for r in active] == [rid], "the FAILED row flipped ACTIVE in place"
    assert await _l2_rows("FAILED") == []


async def test_reconcile_stale_nil_allocation_join_flips_released_with_no_driver_call():
    """A stale FAILED intended-ACTIVE row holding the nil-UUID allocation placeholder
    has no VLAN number to drive remove_from_vlan against, and the nil allocation proves
    the build never reached the driver, so it flips RELEASED directly (issue #491)."""
    rid = await _seed_l2_failed(
        "0/0/7", uuid.UUID(int=0), attempts=0, err="recorded hop unresolvable: no VLAN allocation"
    )
    calls = await _reconcile([])

    assert calls == [], "no driver call may settle a nil-allocation stale join"
    released = await _l2_rows("RELEASED")
    assert [r.id for r in released] == [rid]
    assert await _l2_rows("FAILED") == []


# --- switch cannot be driven: parks adds and still-live removes FAILED --------


async def test_apply_l2_memberships_switch_not_found_parks_adds_and_removes_failed():
    """A switch that does not resolve in inventory parks every add on it FAILED
    intended ACTIVE and every still-live remove FAILED intended RELEASED, tagged with
    the pinned unresolvable reason, without any driver call.

    Both live callers of _apply_l2_memberships (the wiring_changed reconcile and the
    retry channel) pre-filter an unresolvable switch out of `adds` before this
    function ever sees it (derivation classifies the endpoint device first), so this
    exercises the function's own defensive branch directly rather than trying to
    contrive an unreachable end-to-end path.
    """
    gone_switch = str(uuid.uuid4())
    # Scoped ONLY to gone_switch (unlike _seed_alloc's default [SW_L2]): the vlan
    # define pre-pass and orphan-release tail _apply_l2_memberships itself runs
    # would otherwise drive real calls against SW_L2, muddying the "no driver call"
    # assertion below with activity unrelated to this switch's own resolution.
    async with TestSessionLocal() as s:
        va_row = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[gone_switch],
            defined_switch_ids=[],
            status="ACTIVE",
        )
        s.add(va_row)
        await s.commit()
        await s.refresh(va_row)
        va = va_row.id
        # membership_needs_remove only parks a remove that is believed live; seed
        # the pre-existing ACTIVE row the remove is meant to tear down.
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(gone_switch),
                port="0/0/9",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()

    async def device_fetch(device_id, client=None):
        return None if str(device_id) == gone_switch else DEVICES.get(str(device_id))

    execute_fn, calls = _l2_recorder()
    ctx = StubUpstreamReader(devices=device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l2_memberships(
            RES_ID,
            [
                {
                    "switch_device_id": gone_switch,
                    "port": "0/0/9",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                }
            ],
            [
                {
                    "switch_device_id": gone_switch,
                    "port": "0/0/1",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                }
            ],
            ctx,
            _db_session_factory(),
        )

    assert calls == [], "an unresolvable switch must never be driven"
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    by_port = {r.port: r for r in rows}
    expected_error = f"{WIRING_UNRESOLVABLE_REASON}: L2 switch {gone_switch} not found"
    assert by_port["0/0/1"].status == "FAILED"
    assert by_port["0/0/1"].intended == "ACTIVE"
    assert by_port["0/0/1"].last_error == expected_error, (
        "must be the switch-not-found message, not the template-not-found variant"
    )
    assert by_port["0/0/9"].status == "FAILED"
    assert by_port["0/0/9"].intended == "RELEASED"
    assert by_port["0/0/9"].last_error == expected_error


async def test_reconcile_template_not_found_parks_add_failed():
    """A switch that resolves but whose template lookup 404s is the same park path,
    tagged with the template-not-found variant of the pinned reason."""
    from contextlib import ExitStack

    execute_fn, calls = _l2_recorder()
    patches = [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1},
            _db_session_factory(),
            reader=_reader([_wire(DUT1, "eth0", SW_L2, "0/0/1")], template=None),
        )

    assert calls == [], "a missing template must never be driven"
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    assert rows[0].status == "FAILED"
    assert "template for L2 switch" in rows[0].last_error
    assert "not found" in rows[0].last_error


async def test_reconcile_driver_load_raises_parks_add_failed_no_driver_call():
    """A broken package (DriverPackageError) during the create_vlan define parks the
    add FAILED with the pinned non-retryable reason and the sanitized class name, and
    fires no driver call (issue #1002; the transient case is in
    test_wiring_driver_load_classification)."""
    from contextlib import ExitStack

    from app.services.driver_loader import DriverPackageError

    execute_fn, calls = _l2_recorder()
    patches = [
        patch(
            "app.services.driver_loader.load_driver",
            new=AsyncMock(side_effect=DriverPackageError("package corrupt")),
        ),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1},
            _db_session_factory(),
            reader=_reader([_wire(DUT1, "eth0", SW_L2, "0/0/1")], template=TEMPLATE_DATA),
        )

    assert calls == [], "a driver that cannot load must never be driven"
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    assert rows[0].status == "FAILED"
    assert rows[0].last_error == (
        f"{WIRING_UNRESOLVABLE_REASON}: driver load failed: DriverPackageError"
    )
    assert rows[0].attempts == 0


async def test_reconcile_login_failure_parks_add_and_remove_failed_no_port_ops():
    """A per-switch login failure parks every pair on that switch FAILED, tagged with
    its direction, and no add_to_vlan/remove_from_vlan op ever reaches the driver
    (only the login attempt does)."""
    va = await _seed_alloc()
    remove_id = await _seed_l2_failed("0/0/9", va, attempts=0, err="stale")
    async with TestSessionLocal() as s:
        row = await s.get(L2PortAssignment, remove_id)
        row.status = "ACTIVE"
        row.last_error = None
        await s.commit()

    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        if action == "login":
            return {"success": False, "output": None, "error": "auth failed", "duration_ms": 1}
        return SUCCESS_RESULT

    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")], execute_fn=execute_fn, calls=calls)

    assert [c for c in calls if c[0] in ("add_to_vlan", "remove_from_vlan")] == [], (
        "no port op may fire when login fails"
    )
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    by_port = {r.port: r for r in rows}
    assert by_port["0/0/1"].status == "FAILED"
    assert by_port["0/0/1"].intended == "ACTIVE"
    assert "driver login failed" in by_port["0/0/1"].last_error
    assert "auth failed" in by_port["0/0/1"].last_error
    assert by_port["0/0/9"].status == "FAILED"
    assert by_port["0/0/9"].intended == "RELEASED"
    assert "driver login failed" in by_port["0/0/9"].last_error


async def test_reconcile_no_allocation_for_fabric_parks_add_failed_no_driver_call():
    """When _resolve_add_allocations cannot resolve a VLAN allocation for a switch's
    fabric (an upstream fabric lookup or allocation failure), the join is parked
    FAILED intended ACTIVE with the pinned unresolvable reason, and the driver is
    never called for it: the retry channel is the recovery path, not this pass."""
    from contextlib import ExitStack

    execute_fn, calls = _l2_recorder()
    patches = [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch(
            "app.services.nats_consumer._resolve_add_allocations",
            new=AsyncMock(return_value={}),
        ),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1},
            _db_session_factory(),
            reader=_reader([_wire(DUT1, "eth0", SW_L2, "0/0/1")], template=TEMPLATE_DATA),
        )

    assert calls == [], "an unresolved allocation must never be driven"
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert str(rows[0].vlan_assignment_id) == "00000000-0000-0000-0000-000000000000", (
        "no allocation resolved: the row carries the nil-UUID placeholder, not a real id"
    )
    assert "no VLAN allocation for fabric" in rows[0].last_error


# --- _apply_l2_memberships idempotency gates: already-settled adds/removes skip ---
#
# Both live callers only ever pass an add/remove genuinely outside the current DB
# state (the intended/current diff excludes anything already matching), so these
# in-pass idempotency re-checks are exercised directly against _apply_l2_memberships,
# covering a redelivery or a race that lands a duplicate item in the same batch.


async def test_apply_l2_memberships_add_already_active_is_skipped_no_driver_call():
    """An add whose (switch, port) is already an ACTIVE membership for this
    reservation is a convergent no-op: is_membership_active gates it out before any
    add_to_vlan call, while a genuinely new add on the same switch still drives."""
    async with TestSessionLocal() as s:
        va_row = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[SW_L2],
            status="ACTIVE",
        )
        s.add(va_row)
        await s.commit()
        await s.refresh(va_row)
        va = va_row.id
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(SW_L2),
                port="0/0/1",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()

    execute_fn, calls = _l2_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l2_memberships(
            RES_ID,
            [],
            [
                {
                    "switch_device_id": SW_L2,
                    "port": "0/0/1",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                },
                {
                    "switch_device_id": SW_L2,
                    "port": "0/0/2",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                },
            ],
            ctx,
            _db_session_factory(),
        )

    actions = [(a, p) for a, p, _v in calls]
    assert ("add_to_vlan", "0/0/1") not in actions, "already-ACTIVE membership skips the driver"
    assert ("add_to_vlan", "0/0/2") in actions, "the genuinely new add still drives"
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L2PortAssignment))).scalars().all()
    by_port = {r.port: r for r in rows}
    assert by_port["0/0/1"].status == "ACTIVE", "the pre-existing row is untouched"
    assert by_port["0/0/2"].status == "ACTIVE"


async def test_apply_l2_memberships_remove_not_live_is_skipped_no_driver_call():
    """A remove whose (switch, port) is not believed live (no row at all) is a
    convergent no-op: membership_needs_remove gates it out before any
    remove_from_vlan call, while a genuinely live remove on the same switch still
    drives."""
    async with TestSessionLocal() as s:
        va_row = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[SW_L2],
            status="ACTIVE",
        )
        s.add(va_row)
        await s.commit()
        await s.refresh(va_row)
        va = va_row.id
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(SW_L2),
                port="0/0/9",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()

    execute_fn, calls = _l2_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l2_memberships(
            RES_ID,
            [
                # 0/0/5 has no matching DB row at all: not believed live.
                {
                    "switch_device_id": SW_L2,
                    "port": "0/0/5",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                },
                {
                    "switch_device_id": SW_L2,
                    "port": "0/0/9",
                    "vlan_assignment_id": va,
                    "vlan_id": 100,
                },
            ],
            [],
            ctx,
            _db_session_factory(),
        )

    actions = [(a, p) for a, p, _v in calls]
    assert ("remove_from_vlan", "0/0/5") not in actions, "not-believed-live skips the driver"
    assert ("remove_from_vlan", "0/0/9") in actions, "the genuinely live remove still drives"


# --- Every L2 driver action is audited and called exactly (WIRE-DRIVER-5) ----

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


def _collapse(actions):
    """Consecutive repeats (one action's retried attempts) collapsed to one."""
    out = []
    for action in actions:
        if not out or out[-1] != action:
            out.append(action)
    return out


def _l2_method_kwargs(action, port, vlan_id):
    if action == "add_to_vlan":
        return {"port": port, "vlan_id": vlan_id, "tag": "tagged"}
    if action == "remove_from_vlan":
        return {"port": port, "vlan_id": vlan_id}
    return None


def _assert_l2_run_identity(run, port, method_kwargs):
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
        port,
        None,
    )
    assert run.input_params == run_input_params(AUDIT_CONTEXT, method_kwargs)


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
# The L2 actions whose run stores no output when the sandbox answers an empty one.
L2_DROPS_EMPTY_OUTPUT = frozenset({"logout"})
# The FAILED membership rows the port move leaves when the named action's sandbox call
# raises, as (port, intended, last_error): the class name only, behind the login
# prefix when the login raised.
L2_ROWS_AFTER_RAISE = {
    "login": {
        ("0/0/1", "RELEASED", f"driver login failed: {DRIVER_RAISED_ERROR}"),
        ("0/0/2", "ACTIVE", f"driver login failed: {DRIVER_RAISED_ERROR}"),
    },
    "remove_from_vlan": {("0/0/1", "RELEASED", DRIVER_RAISED_ERROR)},
    "add_to_vlan": {("0/0/2", "ACTIVE", DRIVER_RAISED_ERROR)},
    "logout": set(),
}


@pytest.mark.parametrize(
    "recorder_kwargs",
    [
        {},
        {"empty_output": True},
        {"fail": ("login",)},
        {"fail": ("remove_from_vlan",)},
        {"fail": ("add_to_vlan",)},
        {"fail": ("logout",)},
        {"raises": ("login",)},
        {"raises": ("remove_from_vlan",)},
        {"raises": ("add_to_vlan",)},
        {"raises": ("logout",)},
    ],
    ids=[
        "all_succeed",
        "all_succeed_empty_output",
        "login_fails",
        "remove_fails",
        "add_fails",
        "logout_fails",
        "login_raises",
        "remove_raises",
        "add_raises",
        "logout_raises",
    ],
)
async def test_every_l2_driver_action_writes_one_run_matching_its_sandbox_call(recorder_kwargs):
    """A port move on an already-defined VLAN drives login, the removal of the old
    port, the join of the new one, and logout, in that order, and each writes exactly
    one run whose status, output, error, and timestamps are the sandbox's answer to the
    action's last attempt, with the switch, driver, reservation, nil user, port,
    redacted context, and arguments as WIRE-DRIVER-5 lists them; nothing else writes a
    run. An empty output is stored as JSON null, except on the logout run, which
    stores none. Each sandbox call carries exactly the wiring retry's keywords. A
    failing login drives nothing more. A raise is recorded by its class name,
    `driver raised SandboxCallRaised`, on the action's run and on the membership rows
    it fails, and its message is stored in no row."""
    audit = {"device_fetch": _audit_device_fetch, "template": TEMPLATE_WITH_SECRET}
    # DUT2 on 0/0/9 stays a member through both passes, so the allocation is never
    # freed and no delete_vlan definition op joins the pass.
    held = _wire(DUT2, "eth0", SW_L2, "0/0/9")
    await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1"), held], fork_version=1, **audit)
    async with TestSessionLocal() as s:
        vlan_id = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE")))
            .scalar_one()
            .vlan_id
        )
        await s.execute(delete(ExecutionRun))
        await s.commit()

    recorder = SandboxRecorder(**recorder_kwargs)
    with no_retry_backoff():
        await _reconcile(
            [_wire(DUT1, "eth0", SW_L2, "0/0/2"), held],
            fork_version=2,
            execute_fn=recorder,
            calls=[],
            **audit,
        )

    expected = ["login", "remove_from_vlan", "add_to_vlan", "logout"]
    if ("login",) in (recorder_kwargs.get("fail"), recorder_kwargs.get("raises")):
        expected = ["login"]
    assert _collapse(c.action for c in recorder.calls) == expected
    port_of = {"remove_from_vlan": "0/0/1", "add_to_vlan": "0/0/2"}
    runs = await read_runs(TestSessionLocal)
    assert sorted((r.action, r.port_a) for r in runs) == sorted(
        (action, port_of.get(action)) for action in expected
    ), "exactly one run per driven action, and no other run"
    assert_runs_audit_calls(runs, recorder, drops_empty_output=L2_DROPS_EMPTY_OUTPUT)
    for run in runs:
        port = port_of.get(run.action)
        _assert_l2_run_identity(run, port, _l2_method_kwargs(run.action, port, vlan_id))
    for call in recorder.calls:
        assert_sandbox_call(
            call,
            **WIRING_CALL,
            action=call.action,
            method_kwargs=_l2_method_kwargs(call.action, port_of.get(call.action), vlan_id),
        )
    if "raises" in recorder_kwargs:
        (raised,) = recorder_kwargs["raises"]
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(L2PortAssignment))).scalars().all()
        failed = {(r.port, r.intended, r.last_error) for r in rows if r.status == "FAILED"}
        assert failed == L2_ROWS_AFTER_RAISE[raised]
    await assert_text_stored_nowhere(TestSessionLocal)


@pytest.mark.parametrize(
    "recorder_kwargs",
    [
        {},
        {"empty_output": True},
        {"fail": ("remove_from_vlan",)},
        {"raises": ("remove_from_vlan",)},
    ],
    ids=["succeeds", "succeeds_empty_output", "fails", "raises"],
)
async def test_lost_join_undo_writes_one_run_matching_its_sandbox_call(recorder_kwargs):
    """The undo of a join that lost to its allocation's release (issue #1413) is a
    driver action like any other: one remove_from_vlan run carrying the sandbox's
    outcome (an empty output stored as JSON null; a raise by its class name, its
    message stored in no row), the port, and the arguments, and the sandbox gets
    exactly the wiring retry's keywords. The answer is whether the removal succeeded.
    No live membership holds the number here, so the removal is driven."""
    from app.services.nats_consumer import _undo_lost_join

    recorder = SandboxRecorder(**recorder_kwargs)
    with (
        no_retry_backoff(),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=recorder),
    ):
        async with TestSessionLocal() as db:
            ok = await _undo_lost_join(
                db,
                "/tmp/driver",
                AUDIT_CONTEXT,
                {"HERD_password"},
                uuid.UUID(SW_L2),
                uuid.UUID(DRIVER_ID),
                "sha256abc",
                uuid.UUID(RES_ID),
                "0/0/7",
                321,
            )

    assert ok is not ("fail" in recorder_kwargs or "raises" in recorder_kwargs)
    runs = await read_runs(TestSessionLocal)
    assert [r.action for r in runs] == ["remove_from_vlan"]
    assert_runs_audit_calls(runs, recorder)
    method_kwargs = {"port": "0/0/7", "vlan_id": 321}
    _assert_l2_run_identity(runs[0], "0/0/7", method_kwargs)
    for call in recorder.calls:
        assert_sandbox_call(
            call, **WIRING_CALL, action="remove_from_vlan", method_kwargs=method_kwargs
        )
    await assert_text_stored_nowhere(TestSessionLocal)


# --- an L2 key holding an ACTIVE and a FAILED row (issue #2009) ---
#
# Before #2029 the membership index covered ACTIVE rows only, so one (reservation,
# switch, port) key could hold an ACTIVE membership and a FAILED leave beside it on the
# same allocation; since #2029 the one-live-row index refuses that, so the layout is
# seeded below the guard (tests/_ledger_live_key_index.py). Each case
# runs with each row written first (the FAILED one also older with the smaller id), so no
# answer can come from the order the rows were written in.


async def _seed_active_and_failed_leave(active_first):
    from datetime import datetime, timedelta, timezone

    await drop_live_key_indexes(test_engine)
    va = await _seed_alloc()
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")
    rows = [("active", "ACTIVE", None, 0, None), ("failed", "FAILED", "RELEASED", 2, "boom")]
    if not active_first:
        rows.reverse()
    ids = {}
    async with TestSessionLocal() as s:
        for (name, status, intended, attempts, err), (at, row_id) in zip(
            rows, [(t0, low), (t0 + timedelta(minutes=1), high)], strict=True
        ):
            s.add(
                L2PortAssignment(
                    id=row_id,
                    reservation_id=uuid.UUID(RES_ID),
                    vlan_assignment_id=va,
                    switch_device_id=uuid.UUID(SW_L2),
                    port="0/0/1",
                    status=status,
                    intended=intended or "ACTIVE",
                    attempts=attempts,
                    last_error=err,
                    created_at=at,
                )
            )
            ids[name] = row_id
        await s.commit()
    return ids


async def _l2_row(row_id):
    async with TestSessionLocal() as s:
        r = await s.get(L2PortAssignment, row_id)
        return r.status, r.intended, r.attempts, r.last_error


@pytest.mark.parametrize("remove_fails", [False, True], ids=["removed", "remove-failed"])
@pytest.mark.parametrize("active_first", [True, False], ids=["active-first", "failed-first"])
async def test_a_reconcile_dropping_a_port_beside_a_failed_leave_records_the_active_row(
    active_first, remove_fails
):
    """A save drops the port: the ACTIVE membership's removal is driven and recorded on
    the ACTIVE row (released after a removal, FAILED intended RELEASED after a failed
    one); the FAILED leave beside it on the same allocation is left as it was."""
    ids = await _seed_active_and_failed_leave(active_first)
    before = await _l2_row(ids["failed"])
    execute_fn, calls = _l2_recorder(fail={("remove_from_vlan", "0/0/1")} if remove_fails else None)
    await _reconcile([], fork_version=2, execute_fn=execute_fn, calls=calls)

    assert {(a, p) for a, p, _v in calls if a == "remove_from_vlan"} == {
        ("remove_from_vlan", "0/0/1")
    }
    status, intended, _attempts, _err = await _l2_row(ids["active"])
    expected = ("FAILED", "RELEASED") if remove_fails else ("RELEASED", "RELEASED")
    assert (status, intended) == expected
    assert await _l2_row(ids["failed"]) == before


async def test_a_join_racing_another_replicas_failed_join_leaves_one_row():
    """Issue #2029 through the consumer's real reconcile: this replica's join of the
    port succeeds while another replica's join of the same port on the same allocation
    failed, and the other's failure write by key commits between this join's reads and
    its insert. Before #2029 both rows landed (the membership index covers ACTIVE rows
    only): an ACTIVE row and a FAILED build of one key. Now the join's insert is refused
    by the one-live-row index and its lost round flips the other replica's FAILED row
    ACTIVE, its attempts kept: one live row for the key."""
    from app.services import l2_membership_service as l2svc
    from app.services.l2_membership_service import record_l2_failed

    real_insert = l2svc.insert_live_row
    raced = []

    async def insert_after_the_other_replica(db, row, what):
        if not raced:
            raced.append(row.status)
            async with TestSessionLocal() as other:
                await record_l2_failed(
                    other,
                    RES_ID,
                    row.vlan_assignment_id,
                    SW_L2,
                    "0/0/1",
                    1,
                    "boom",
                    intended="ACTIVE",
                )
        return await real_insert(db, row, what)

    with patch.object(l2svc, "insert_live_row", new=insert_after_the_other_replica):
        calls = await _reconcile([_wire(DUT1, "eth0", SW_L2, "0/0/1")])
    assert raced == ["ACTIVE"], "the join reached its insert"
    assert [(a, p) for a, p, _v in calls if a == "add_to_vlan"] == [("add_to_vlan", "0/0/1")]
    rows = await _l2_rows()
    assert [(r.status, r.intended, r.attempts, r.last_error) for r in rows] == [
        ("ACTIVE", "ACTIVE", 1, None)
    ]
