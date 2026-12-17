"""Protected ports in wiring (ADR 0019 phase 1, BB-PROT-2 to BB-PROT-5).

Functional tests through the real applies, the wiring_changed handler, and both retry
channels, with an in-memory SQLite ledger, a stub reader whose `protected_ports` table
plays cabling, and a recorded sandbox (`execute_driver_method`), so the wiring choke
`_run_driver_with_retry` runs for real. Each rule is pinned both ways: a protected port is
refused or left out, and an ordinary port beside it is driven as before. A removal that
undoes a ledger row is driven without any protected-port read, and a cabling outage
defers a pass before any driver call.
"""

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import (
    _apply_l2_memberships,
    _apply_wiring_pairs,
    _derive_l2_memberships,
    _teardown_from_ledgers,
    handle_wiring_changed,
)
from app.services.wiring.upstream import ProtectedPortsUnavailable, TransientUpstreamError
from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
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


def _sessions():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


SW_L1 = str(uuid.uuid4())
SW_L1_B = str(uuid.uuid4())
SW_L2 = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DUT3 = str(uuid.uuid4())
PANEL = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
FABRIC = uuid.uuid4()
DRIVER_OF = {SW_L1: str(uuid.uuid4()), SW_L1_B: str(uuid.uuid4()), SW_L2: str(uuid.uuid4())}
TEMPLATE = {"id": "tmpl-1", "name": "T", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}
TRUNK = "0/0/9"


def _dev(device_id, ctype):
    return {
        "id": device_id,
        "name": ctype,
        "template_id": "tmpl-1",
        "driver_id": DRIVER_OF.get(device_id, str(uuid.uuid4())),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


DEVICES = {
    SW_L1: _dev(SW_L1, "Layer 1 Switch"),
    SW_L1_B: _dev(SW_L1_B, "Layer 1 Switch"),
    SW_L2: _dev(SW_L2, "Layer 2 Switch"),
    DUT1: _dev(DUT1, "Server"),
    DUT2: _dev(DUT2, "Server"),
    DUT3: _dev(DUT3, "Server"),
    PANEL: _dev(PANEL, "Patch Panel"),
}


def _wire(device_a, port_a, device_b, port_b, edge_key=None):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": None,
        "edge_key": edge_key,
    }


def _protected(table):
    """A per-device protected-port table: `table` maps a device to its protected ports;
    every other device has none."""
    return lambda device_id: table.get(device_id, ())


def _reader(wires, protected=None):
    return StubUpstreamReader(
        devices=lambda d: DEVICES.get(str(d)),
        templates=always(TEMPLATE),
        fork_intents=always(wires),
        protected_ports=protected if protected is not None else _protected({}),
    )


class _Sandbox:
    """The recorded driver child: every call is (device id, action, method kwargs)."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, driver_path, action, context, **kwargs):
        self.calls.append((context.get("HERD_device_id"), action, kwargs.get("method_kwargs")))
        return SUCCESS

    def port_calls(self):
        return [
            (device, action, kwargs)
            for device, action, kwargs in self.calls
            if action not in ("login", "logout", "create_vlan", "delete_vlan")
        ]


def _stack(sandbox):
    stack = ExitStack()
    stack.load = AsyncMock(return_value="/tmp/driver")
    stack.enter_context(patch("app.services.driver_loader.load_driver", new=stack.load))
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=sandbox)
    )
    stack.enter_context(
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC))
    )
    return stack


def _loaded_drivers(load: AsyncMock) -> set[str]:
    return {str(call.args[1]) for call in load.await_args_list}


async def _rows(model):
    async with TestSessionLocal() as s:
        return (await s.execute(select(model))).scalars().all()


def _protected_reason(label, switch_id, port):
    return f"recorded hop unresolvable: port {port} of {label} {switch_id} is protected"


# --- BB-PROT-2: a protected port is never a VLAN member -----------------------------


@pytest.mark.parametrize(
    "far_end",
    [
        [_wire(DUT1, "eth0", SW_L2, TRUNK)],
        [_wire(PANEL, "p1", SW_L2, TRUNK)],
        [_wire(DUT1, "eth0", SW_L1, "1/1", "e"), _wire(SW_L1, "1/2", SW_L2, TRUNK, "e")],
    ],
    ids=["device", "patch-panel", "through-l1"],
)
async def test_a_protected_port_is_never_a_member_whatever_is_at_the_far_end(far_end):
    wires = [*far_end, _wire(DUT2, "eth0", SW_L2, "0/0/1")]
    ctx = _reader(wires, _protected({SW_L2: (TRUNK,)}))
    assert await _derive_l2_memberships(wires, ctx) == {(SW_L2, "0/0/1")}
    unprotected = _reader(wires)
    assert await _derive_l2_memberships(wires, unprotected) == {
        (SW_L2, TRUNK),
        (SW_L2, "0/0/1"),
    }


async def test_the_membership_walk_reads_protected_ports_once_for_its_switches():
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2, "0/0/2")]
    ctx = _reader(wires)
    await _derive_l2_memberships(wires, ctx)
    assert ctx.reads_of("protected_ports") == [(SW_L2,)]


async def test_the_membership_walk_fails_closed_when_cabling_gives_no_answer():
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    ctx = _reader(wires, always(ProtectedPortsUnavailable("down")))
    with pytest.raises(ProtectedPortsUnavailable):
        await _derive_l2_memberships(wires, ctx)


# --- BB-PROT-3 through the wiring_changed pass -------------------------------------


async def _pass(wires, protected=None, sandbox=None, version=1):
    sandbox = sandbox or _Sandbox()
    reader = _reader(wires, protected)
    with _stack(sandbox) as stack:
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": version}, _sessions(), reader=reader
        )
    return sandbox, stack.load, reader


async def test_the_pass_never_adds_a_protected_port_to_the_vlan():
    wires = [_wire(DUT1, "eth0", SW_L2, TRUNK), _wire(DUT2, "eth0", SW_L2, "0/0/1")]
    sandbox, _load, _reader_used = await _pass(wires, _protected({SW_L2: (TRUNK,)}))
    port_calls = sandbox.port_calls()
    assert [(a, k["port"]) for _d, a, k in port_calls] == [("add_to_vlan", "0/0/1")]
    rows = await _rows(L2PortAssignment)
    assert [(r.port, r.status) for r in rows] == [("0/0/1", "ACTIVE")]


async def test_the_pass_refuses_a_cross_connect_on_a_protected_port_and_wires_the_rest():
    wires = [
        _wire(DUT1, "eth0", SW_L1, "1/1", "e1"),
        _wire(SW_L1, "1/2", DUT2, "eth0", "e1"),
        _wire(DUT1, "eth1", SW_L1_B, "2/1", "e2"),
        _wire(SW_L1_B, "2/2", DUT3, "eth0", "e2"),
    ]
    sandbox, load, _r = await _pass(wires, _protected({SW_L1: ("1/2",)}))
    assert [(d, a, k) for d, a, k in sandbox.port_calls()] == [
        (SW_L1_B, "connect_ports", {"port_a": "2/1", "port_b": "2/2"})
    ]
    assert DRIVER_OF[SW_L1] not in _loaded_drivers(load), "no driver load for the switch"
    assert {d for d, _a, _k in sandbox.calls} == {SW_L1_B}
    rows = {str(r.switch_device_id): r for r in await _rows(L1ConnectionAssignment)}
    refused = rows[SW_L1]
    assert (refused.status, refused.intended, refused.attempts) == ("FAILED", "ACTIVE", 0)
    assert refused.last_error == _protected_reason("switch", SW_L1, "1/2")
    assert rows[SW_L1_B].status == "ACTIVE"


async def test_the_pass_reads_protected_ports_once_before_any_driver_call():
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth0", SW_L2, "0/0/2")]
    _sandbox, _load, reader = await _pass(wires)
    reads = reader.reads_of("protected_ports")
    assert len(reads) == 1
    assert set(reads[0]) == {DUT1, DUT2, SW_L2}


async def test_a_carried_delta_pass_reads_its_built_wires_in_the_same_one_read():
    """WIRE-PROT-1: a carried-delta pass prefetches the devices of the intended set AND
    of the delta's built wires in one read, so the L1 apply finds the built switch in
    the reader's cache. Here the built hop's switch is not in the intended set."""
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), last_applied_fork_version=1))
        await s.commit()
    intended = [_wire(DUT3, "eth0", SW_L2, "0/0/1")]
    sandbox = _Sandbox()
    reader = _reader(intended)
    with _stack(sandbox):
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 2, "released": [], "built": L1_WIRES},
            _sessions(),
            reader=reader,
        )
    reads = reader.reads_of("protected_ports")
    assert len(reads) == 1, reads
    assert set(reads[0]) == {DUT3, SW_L2, DUT1, SW_L1, DUT2}
    assert (SW_L1, "connect_ports", {"port_a": "1/1", "port_b": "1/2"}) in sandbox.port_calls()


@pytest.mark.parametrize(
    "answer",
    [ProtectedPortsUnavailable("down"), TransientUpstreamError("timeout")],
    ids=["unavailable", "transport"],
)
async def test_a_cabling_outage_defers_the_pass_before_any_driver_call(answer):
    wires = [
        _wire(DUT1, "eth0", SW_L1, "1/1", "e1"),
        _wire(SW_L1, "1/2", DUT2, "eth0", "e1"),
        _wire(DUT3, "eth0", SW_L2, "0/0/1"),
    ]
    sandbox = _Sandbox()
    with pytest.raises(TransientUpstreamError):
        await _pass(wires, always(answer), sandbox=sandbox)
    assert sandbox.calls == []
    assert await _rows(L1ConnectionAssignment) == []
    assert await _rows(L2PortAssignment) == []
    assert await _rows(ReservationWiringState) == [], "the version is not stamped"


async def test_a_cabling_outage_releases_nothing_that_is_live():
    """A live membership on an ordinary port stays ACTIVE and is not removed when the
    next pass cannot read protected ports: the outage is never read as 'protected'."""
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    await _pass(wires)
    sandbox = _Sandbox()
    with pytest.raises(TransientUpstreamError):
        await _pass(wires, always(ProtectedPortsUnavailable("down")), sandbox=sandbox, version=2)
    assert sandbox.calls == []
    assert [(r.port, r.status) for r in await _rows(L2PortAssignment)] == [("0/0/1", "ACTIVE")]


# --- port names in wiring are compared exactly ---------------------------------------

# One switch may hold `ETH1` and `eth1` as two ports: inventory has no rule against it,
# and the ledger and cabling both compare names exactly. Only the manual path folds case.
COUSIN_WIRES = [_wire(DUT1, "eth0", SW_L2, "eth1"), _wire(DUT2, "eth0", SW_L2, "ETH1")]


@pytest.mark.parametrize("shared, member", [("ETH1", "eth1"), ("eth1", "ETH1")])
async def test_the_membership_walk_compares_port_names_exactly(shared, member):
    ctx = _reader(COUSIN_WIRES, _protected({SW_L2: (shared,)}))
    assert await _derive_l2_memberships(COUSIN_WIRES, ctx) == {(SW_L2, member)}


@pytest.mark.parametrize(
    "shared, driven, status",
    [("ETH1", [], "ACTIVE"), ("eth1", [("remove_from_vlan", "eth1")], "RELEASED")],
    ids=["case-cousin-shared", "the-port-itself-shared"],
)
async def test_a_live_member_is_not_cut_when_its_case_cousin_becomes_protected(
    shared, driven, status
):
    wires = [_wire(DUT1, "eth0", SW_L2, "eth1")]
    await _pass(wires)
    sandbox = _Sandbox()
    await _pass(wires, _protected({SW_L2: (shared,)}), sandbox=sandbox, version=2)
    assert [(a, k["port"]) for _d, a, k in sandbox.port_calls()] == driven
    assert [(r.port, r.status) for r in await _rows(L2PortAssignment)] == [("eth1", status)]


# --- BB-PROT-3 in the shared applies (the retry channels' shape) ---------------------


async def _seed_allocation(vlan_id=100):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            fabric_id=FABRIC,
            reservation_id=uuid.UUID(RES_ID),
            vlan_id=vlan_id,
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        return va.id


async def test_the_l2_apply_parks_an_add_on_a_protected_port_with_no_driver_call():
    va = await _seed_allocation()
    sandbox = _Sandbox()
    adds = [
        {"switch_device_id": SW_L2, "port": TRUNK, "vlan_assignment_id": va, "vlan_id": 100},
    ]
    with _stack(sandbox) as stack:
        await _apply_l2_memberships(
            RES_ID, [], adds, _reader([], _protected({SW_L2: (TRUNK,)})), _sessions()
        )
    assert sandbox.calls == []
    stack.load.assert_not_called()
    (row,) = await _rows(L2PortAssignment)
    assert (row.port, row.status, row.intended, row.attempts) == (TRUNK, "FAILED", "ACTIVE", 0)
    assert row.last_error == _protected_reason("L2 switch", SW_L2, TRUNK)


async def test_the_l2_apply_joins_an_ordinary_port_beside_a_protected_one():
    va = await _seed_allocation()
    sandbox = _Sandbox()
    adds = [
        {"switch_device_id": SW_L2, "port": TRUNK, "vlan_assignment_id": va, "vlan_id": 100},
        {"switch_device_id": SW_L2, "port": "0/0/1", "vlan_assignment_id": va, "vlan_id": 100},
    ]
    with _stack(sandbox):
        await _apply_l2_memberships(
            RES_ID, [], adds, _reader([], _protected({SW_L2: (TRUNK,)})), _sessions()
        )
    assert [(a, k["port"]) for _d, a, k in sandbox.port_calls()] == [("add_to_vlan", "0/0/1")]
    statuses = {r.port: r.status for r in await _rows(L2PortAssignment)}
    assert statuses == {TRUNK: "FAILED", "0/0/1": "ACTIVE"}


# --- BB-PROT-4: a removal that undoes the ledger is driven without a read -----------


async def test_a_disconnect_undoing_a_ledger_row_is_driven_on_a_protected_port():
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES_ID),
                switch_device_id=uuid.UUID(SW_L1),
                port_a="1/1",
                port_b="1/2",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()
    sandbox = _Sandbox()
    reader = _reader([], always(ProtectedPortsUnavailable("cabling is down")))
    with _stack(sandbox):
        await _apply_wiring_pairs(
            RES_ID, {SW_L1: [("1/1", "1/2", None)]}, {}, [], reader, _sessions()
        )
    assert sandbox.port_calls() == [(SW_L1, "disconnect_ports", {"port_a": "1/1", "port_b": "1/2"})]
    assert reader.reads_of("protected_ports") == []
    assert [r.status for r in await _rows(L1ConnectionAssignment)] == ["RELEASED"]


async def test_a_vlan_removal_undoing_a_ledger_row_is_driven_on_a_protected_port():
    va = await _seed_allocation()
    async with TestSessionLocal() as s:
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(SW_L2),
                port=TRUNK,
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()
    sandbox = _Sandbox()
    reader = _reader([], always(ProtectedPortsUnavailable("cabling is down")))
    removes = [{"switch_device_id": SW_L2, "port": TRUNK, "vlan_assignment_id": va, "vlan_id": 100}]
    with _stack(sandbox):
        await _apply_l2_memberships(RES_ID, removes, [], reader, _sessions())
    assert [(a, k) for _d, a, k in sandbox.port_calls()] == [
        ("remove_from_vlan", {"port": TRUNK, "vlan_id": 100})
    ]
    assert reader.reads_of("protected_ports") == []
    assert [r.status for r in await _rows(L2PortAssignment)] == ["RELEASED"]


# --- both retry channels -----------------------------------------------------------

L1_WIRES = [_wire(DUT1, "eth0", SW_L1, "1/1", "e1"), _wire(SW_L1, "1/2", DUT2, "eth0", "e1")]


async def _seed_failed_l1(port_a="1/1", port_b="1/2", intended="ACTIVE"):
    async with TestSessionLocal() as s:
        row = L1ConnectionAssignment(
            reservation_id=uuid.UUID(RES_ID),
            switch_device_id=uuid.UUID(SW_L1),
            port_a=port_a,
            port_b=port_b,
            status="FAILED",
            intended=intended,
            attempts=1,
            last_error="driver timed out",
        )
        s.add(row)
        await s.commit()
        return row.id


async def _retry(channel, reader, sandbox):
    with _stack(sandbox):
        if channel == "manual":
            await reattempt_reservation(RES_ID, _sessions(), reader=reader)
        else:
            await run_wiring_retry_tick(_sessions(), reader=reader)


@pytest.mark.parametrize("channel", ["manual", "tick"])
async def test_a_retry_refuses_a_cross_connect_on_a_protected_port_and_the_teardown_undoes_it(
    channel,
):
    """The refused build's row failed with a retryable reason (the connect may have
    landed), so the refusal leaves it as it was, and the terminal teardown still parks it
    and drives its disconnect, with no protected-port read (BB-PROT-4)."""
    row_id = await _seed_failed_l1()
    sandbox = _Sandbox()
    await _retry(channel, _reader(L1_WIRES, _protected({SW_L1: ("1/1",)})), sandbox)
    assert sandbox.calls == []
    async with TestSessionLocal() as s:
        row = await s.get(L1ConnectionAssignment, row_id)
    assert (row.status, row.intended, row.attempts) == ("FAILED", "ACTIVE", 1)
    assert row.last_error == "driver timed out"

    teardown = _Sandbox()
    reader = _reader([], always(ProtectedPortsUnavailable("cabling is down")))
    with _stack(teardown):
        await _teardown_from_ledgers(RES_ID, reader, _sessions())
    assert teardown.port_calls() == [
        (SW_L1, "disconnect_ports", {"port_a": "1/1", "port_b": "1/2"})
    ]
    assert reader.reads_of("protected_ports") == []
    async with TestSessionLocal() as s:
        assert (await s.get(L1ConnectionAssignment, row_id)).status == "RELEASED"


PINNED = "recorded hop unresolvable: endpoint gone"


@pytest.mark.parametrize(
    "status, intended, reason, left",
    [
        ("FAILED", "ACTIVE", "driver timed out", True),
        ("FAILED", "RELEASED", "driver timed out", True),
        ("FAILED", "RELEASED", PINNED, True),
        ("ACTIVE", "ACTIVE", None, True),
        ("FAILED", "ACTIVE", PINNED, False),
    ],
    ids=["build-may-have-landed", "release-pending", "release-pinned", "active", "never-driven"],
)
async def test_an_l1_refusal_leaves_a_row_that_still_owes_an_undo(status, intended, reason, left):
    async with TestSessionLocal() as s:
        row = L1ConnectionAssignment(
            reservation_id=uuid.UUID(RES_ID),
            switch_device_id=uuid.UUID(SW_L1),
            port_a="1/1",
            port_b="1/2",
            status=status,
            intended=intended,
            attempts=2,
            last_error=reason,
        )
        s.add(row)
        await s.commit()
        row_id = row.id
    sandbox = _Sandbox()
    with _stack(sandbox):
        await _apply_wiring_pairs(
            RES_ID,
            {},
            {SW_L1: [("1/2", "1/1", None)]},
            [],
            _reader([], _protected({SW_L1: ("1/1",)})),
            _sessions(),
        )
    assert sandbox.calls == []
    rows = await _rows(L1ConnectionAssignment)
    assert [r.id for r in rows] == [row_id], "the refusal adds no second row"
    (row,) = rows
    if left:
        assert (row.status, row.intended, row.attempts, row.last_error) == (
            status,
            intended,
            2,
            reason,
        )
    else:
        assert (row.status, row.intended, row.attempts) == ("FAILED", "ACTIVE", 2)
        assert row.last_error == _protected_reason("switch", SW_L1, "1/1")


@pytest.mark.parametrize(
    "status, intended, reason, left",
    [
        ("FAILED", "ACTIVE", "driver timed out", True),
        ("FAILED", "RELEASED", "driver timed out", True),
        ("ACTIVE", "ACTIVE", None, True),
        ("FAILED", "ACTIVE", PINNED, False),
    ],
    ids=["build-may-have-landed", "release-pending", "active", "never-driven"],
)
async def test_an_l2_refusal_leaves_a_row_that_still_owes_an_undo(status, intended, reason, left):
    va = await _seed_allocation()
    async with TestSessionLocal() as s:
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(SW_L2),
                port=TRUNK,
                status=status,
                intended=intended,
                attempts=2,
                last_error=reason,
            )
        )
        await s.commit()
    sandbox = _Sandbox()
    adds = [{"switch_device_id": SW_L2, "port": TRUNK, "vlan_assignment_id": va, "vlan_id": 100}]
    with _stack(sandbox):
        await _apply_l2_memberships(
            RES_ID, [], adds, _reader([], _protected({SW_L2: (TRUNK,)})), _sessions()
        )
    assert sandbox.calls == []
    (row,) = await _rows(L2PortAssignment)
    if left:
        assert (row.status, row.intended, row.last_error) == (status, intended, reason)
    else:
        assert (row.status, row.intended) == ("FAILED", "ACTIVE")
        assert row.last_error == _protected_reason("L2 switch", SW_L2, TRUNK)


@pytest.mark.parametrize("channel", ["manual", "tick"])
async def test_a_retry_drives_a_cross_connect_on_an_ordinary_port(channel):
    row_id = await _seed_failed_l1()
    sandbox = _Sandbox()
    await _retry(channel, _reader(L1_WIRES), sandbox)
    assert sandbox.port_calls() == [(SW_L1, "connect_ports", {"port_a": "1/1", "port_b": "1/2"})]
    async with TestSessionLocal() as s:
        assert (await s.get(L1ConnectionAssignment, row_id)).status == "ACTIVE"


@pytest.mark.parametrize("channel", ["manual", "tick"])
@pytest.mark.parametrize(
    "shared, driven", [("GE1", True), ("ge1", False)], ids=["case-cousin", "itself"]
)
async def test_a_retry_compares_port_names_exactly(channel, shared, driven):
    wires = [_wire(DUT1, "eth0", SW_L1, "ge1", "e1"), _wire(SW_L1, "ge2", DUT2, "eth0", "e1")]
    row_id = await _seed_failed_l1("ge1", "ge2")
    sandbox = _Sandbox()
    await _retry(channel, _reader(wires, _protected({SW_L1: (shared,)})), sandbox)
    connect = (SW_L1, "connect_ports", {"port_a": "ge1", "port_b": "ge2"})
    assert sandbox.port_calls() == ([connect] if driven else [])
    async with TestSessionLocal() as s:
        row = await s.get(L1ConnectionAssignment, row_id)
    assert row.status == ("ACTIVE" if driven else "FAILED")


@pytest.mark.parametrize("channel", ["manual", "tick"])
async def test_a_retry_with_cabling_down_drives_no_build_and_still_drives_a_release(channel):
    build_id = await _seed_failed_l1()
    release_id = await _seed_failed_l1("1/3", "1/4", intended="RELEASED")
    sandbox = _Sandbox()
    await _retry(channel, _reader(L1_WIRES, always(ProtectedPortsUnavailable("down"))), sandbox)
    assert sandbox.port_calls() == [(SW_L1, "disconnect_ports", {"port_a": "1/3", "port_b": "1/4"})]
    async with TestSessionLocal() as s:
        build = await s.get(L1ConnectionAssignment, build_id)
        release = await s.get(L1ConnectionAssignment, release_id)
    assert (build.status, build.last_error) == ("FAILED", "driver timed out")
    assert release.status == "RELEASED"


@pytest.mark.parametrize("channel", ["manual", "tick"])
async def test_a_retry_never_adds_a_protected_port_to_a_vlan(channel):
    va = await _seed_allocation()
    async with TestSessionLocal() as s:
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va,
                switch_device_id=uuid.UUID(SW_L2),
                port=TRUNK,
                status="FAILED",
                intended="ACTIVE",
                attempts=1,
                last_error="driver timed out",
            )
        )
        await s.commit()
    sandbox = _Sandbox()
    wires = [_wire(DUT1, "eth0", SW_L2, TRUNK)]
    await _retry(channel, _reader(wires, _protected({SW_L2: (TRUNK,)})), sandbox)
    # The port is no longer an intended member (BB-PROT-2), so the build is settled as
    # stale for the release direction: nothing is driven by this pass.
    assert sandbox.calls == []
    assert [(r.status, r.intended, r.last_error) for r in await _rows(L2PortAssignment)] == [
        ("FAILED", "RELEASED", "build intent gone; pending release")
    ]


@pytest.mark.parametrize("channel", ["manual", "tick"])
async def test_an_l2_retry_with_cabling_down_drives_no_join_and_still_drives_a_leave(channel):
    va = await _seed_allocation()
    async with TestSessionLocal() as s:
        build = L2PortAssignment(
            reservation_id=uuid.UUID(RES_ID),
            vlan_assignment_id=va,
            switch_device_id=uuid.UUID(SW_L2),
            port="0/0/1",
            status="FAILED",
            intended="ACTIVE",
            attempts=1,
            last_error="driver timed out",
        )
        leave = L2PortAssignment(
            reservation_id=uuid.UUID(RES_ID),
            vlan_assignment_id=va,
            switch_device_id=uuid.UUID(SW_L2),
            port="0/0/2",
            status="FAILED",
            intended="RELEASED",
            attempts=1,
            last_error="driver timed out",
        )
        s.add_all([build, leave])
        await s.commit()
        build_id, leave_id = build.id, leave.id
    sandbox = _Sandbox()
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1")]
    await _retry(channel, _reader(wires, always(ProtectedPortsUnavailable("down"))), sandbox)
    assert [(a, k["port"]) for _d, a, k in sandbox.port_calls()] == [("remove_from_vlan", "0/0/2")]
    async with TestSessionLocal() as s:
        kept = await s.get(L2PortAssignment, build_id)
        left = await s.get(L2PortAssignment, leave_id)
    assert (kept.status, kept.intended, kept.last_error) == ("FAILED", "ACTIVE", "driver timed out")
    assert left.status == "RELEASED"
