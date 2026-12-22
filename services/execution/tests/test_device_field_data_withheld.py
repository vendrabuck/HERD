"""Execution never drives a device inventory answered with part of its field_data
withheld (issue #1842).

Inventory answers a device whose stored `field_data` nests deeper than its bound
without the top-level keys that make it so, with `field_data_withheld` true
(INV-DEV-19). A driver given that device's context would run with fields missing, so
every path that drives a device refuses one, before any run row is written and before
any driver is loaded or run, through the one check
`execution_service.device_field_data_withheld`:

- the on-demand routes (`POST /device-check`, `POST /execute`, `POST /execute/internal`,
  `POST /runs/{id}/retry`) and the health poll read the device through `fetch_device`,
  which answers 409 `device_field_data_withheld` (CFG-EXEC-17); the poll records the
  device UNREACHABLE, a failed poll, as for any device read that fails (OPS-POLL-7);
- the wiring applies (L1, L2 memberships and VLAN definitions, L3, and the L3 VRF
  gate) judge the switch read through `nats_consumer.wiring_switch_read_failure` and
  pin the switch's rows FAILED under `wiring_field_data_withheld_reason`, with no
  attempt counted, which no retry channel drives and the admin re-drive takes up
  (WIRE-DRIVER-9, WIRE-RETRY-21).

Each path is run twice: with the flag true (no driver load, no driver call, the
documented outcome) and with the same device and the flag false (it runs), so a test
cannot pass by never reaching the driver at all. An answer without the key, as an
older inventory sends, runs like false.
"""

import logging
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.routers.executions import (
    _require_internal_token,
    get_current_user_payload,
    require_admin,
)
from app.services import execution_service as ex_service
from app.services import health_scheduler
from app.services.execution_service import (
    DEVICE_FIELD_DATA_WITHHELD_MESSAGE,
    device_field_data_withheld,
)
from app.services.health_scheduler import fire_poll
from app.services.nats_consumer import (
    _apply_l2_memberships,
    _apply_l3_adjacency,
    _apply_wiring_pairs,
    _gate_l3_drive_routes,
    wiring_field_data_withheld_reason,
)
from app.services.wiring.upstream import ForkIntent
from app.services.wiring_retry_service import is_retryable_failure
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN_ID = str(uuid.uuid4())
DEVICE_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
SW_L1 = str(uuid.uuid4())
SW_L2 = str(uuid.uuid4())
SW_L3 = str(uuid.uuid4())
SW_L3_B = str(uuid.uuid4())
FABRIC = uuid.uuid4()
ROUTES = [{"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"}]
SUCCESS = {"success": True, "output": None, "error": None, "duration_ms": 1}
REFUSAL = {
    "detail": {"error": "device_field_data_withheld", "message": DEVICE_FIELD_DATA_WITHHELD_MESSAGE}
}
REFUSAL_ACTION = "device_field_data_withheld_refused"

# The withheld flag as inventory answers it, and an answer without the key (an
# inventory from before the field): the second must run like false.
WITHHELD = {"field_data_withheld": True}
NOT_WITHHELD = [{"field_data_withheld": False}, {}]


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    health_scheduler._template_cache.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _device(device_id: str, connection_type: str, flag: dict) -> dict:
    return {
        "id": device_id,
        "name": f"dev-{device_id[:4]}",
        "template_id": TEMPLATE_ID,
        "driver_id": DRIVER_ID,
        "driver_name": "drv",
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": connection_type,
        "field_data": {"ip": "10.0.0.1"},
        **flag,
    }


def test_the_one_check_reads_a_missing_key_and_false_as_not_withheld():
    """An older inventory sends no key: not withheld. Anything but a missing key or
    False reads as withheld, so an answer the check cannot read fails closed."""
    assert device_field_data_withheld({}) is False
    assert device_field_data_withheld({"field_data_withheld": False}) is False
    for value in (True, 1, "true", None, {}, 0, "false", []):
        assert device_field_data_withheld({"field_data_withheld": value}) is True


# --- the on-demand routes and the health poll: fetch_device ----------------------


class _Pipeline:
    """The driver stubs every on-demand path reaches through run_driver_action, and the
    inventory read under fetch_device answering `device`."""

    def __init__(self, monkeypatch, device: dict):
        async def inventory(path, what, not_found_detail):
            return device if what == "device" else {"id": TEMPLATE_ID, "sections": []}

        monkeypatch.setattr(ex_service, "_fetch_inventory_internal", inventory)
        self.load = AsyncMock(return_value="/tmp/driver")
        self.run = MagicMock(return_value=SUCCESS)
        monkeypatch.setattr(ex_service, "load_driver", self.load)
        monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
        monkeypatch.setattr(ex_service, "execute_driver_method", self.run)

    def assert_not_reached(self):
        self.load.assert_not_called()
        self.run.assert_not_called()


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    payload = {"sub": ADMIN_ID, "username": "admin", "role": "admin"}
    app.dependency_overrides[get_current_user_payload] = lambda: payload
    app.dependency_overrides[require_admin] = lambda: payload
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _run_count() -> int:
    async with TestSessionLocal() as session:
        return (await session.execute(select(func.count()).select_from(ExecutionRun))).scalar()


async def _seed_failed_run() -> uuid.UUID:
    async with TestSessionLocal() as session:
        run = ExecutionRun(
            device_id=uuid.UUID(DEVICE_ID),
            driver_id=uuid.UUID(DRIVER_ID),
            driver_sha256="sha",
            action="status",
            user_id=uuid.UUID(ADMIN_ID),
            status="FAILED",
            input_params={"method_kwargs": {}, "dry_run": False},
            initiator="user",
        )
        session.add(run)
        await session.commit()
        return run.id


async def _call(client, route: str):
    body = {"device_id": DEVICE_ID, "user_id": ADMIN_ID}
    if route == "device-check":
        return await client.post("/device-check", json=body)
    if route == "execute":
        return await client.post("/execute", json={**body, "action": "status"})
    if route == "execute-internal":
        return await client.post("/execute/internal", json={**body, "action": "configure"})
    run_id = await _seed_failed_run()
    return await client.post(f"/runs/{run_id}/retry")


ROUTES_UNDER_TEST = ["device-check", "execute", "execute-internal", "retry"]


@pytest.mark.parametrize("route", ROUTES_UNDER_TEST)
async def test_a_route_refuses_a_withheld_device_before_any_run_or_driver(
    client, monkeypatch, caplog, route
):
    pipeline = _Pipeline(monkeypatch, _device(DEVICE_ID, "Management", WITHHELD))
    runs_before = 1 if route == "retry" else 0
    caplog.set_level(logging.WARNING)
    resp = await _call(client, route)
    assert (resp.status_code, resp.json()) == (409, REFUSAL)
    pipeline.assert_not_reached()
    assert await _run_count() == runs_before
    records = [r for r in caplog.records if getattr(r, "action", None) == REFUSAL_ACTION]
    assert [(r.levelno, r.device_id) for r in records] == [(logging.WARNING, DEVICE_ID)]
    assert "10.0.0.1" not in repr([vars(r) for r in records])


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
@pytest.mark.parametrize("route", ROUTES_UNDER_TEST)
async def test_a_route_drives_the_same_device_when_nothing_is_withheld(
    client, monkeypatch, route, flag
):
    pipeline = _Pipeline(monkeypatch, _device(DEVICE_ID, "Management", flag))
    resp = await _call(client, route)
    assert resp.status_code in (200, 201), resp.text
    pipeline.load.assert_awaited()
    pipeline.run.assert_called()


async def _claimed_health_row() -> None:
    """The row a poll always has: the scheduler claims it before it fires the poll."""
    async with TestSessionLocal() as session:
        session.add(
            DeviceHealthStatus(
                device_id=uuid.UUID(DEVICE_ID), next_poll_at=datetime.now(timezone.utc)
            )
        )
        await session.commit()


async def _health_row() -> DeviceHealthStatus:
    async with TestSessionLocal() as session:
        return await session.get(DeviceHealthStatus, uuid.UUID(DEVICE_ID))


async def test_the_health_poll_records_a_withheld_device_unreachable_and_drives_nothing(
    monkeypatch,
):
    """A refused device read is a failed poll (OPS-POLL-7's read-failure rule): the
    device is UNREACHABLE with one more consecutive failure and no run, never HEALTHY."""
    pipeline = _Pipeline(monkeypatch, _device(DEVICE_ID, "Management", WITHHELD))
    await _claimed_health_row()
    await fire_poll(TestSessionLocal, uuid.UUID(DEVICE_ID), 60)
    pipeline.assert_not_reached()
    row = await _health_row()
    assert (row.last_status, row.consecutive_failures, row.last_run_id) == ("UNREACHABLE", 1, None)
    assert await _run_count() == 0


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_the_health_poll_drives_the_same_device_when_nothing_is_withheld(monkeypatch, flag):
    pipeline = _Pipeline(monkeypatch, _device(DEVICE_ID, "Management", flag))
    await _claimed_health_row()
    await fire_poll(TestSessionLocal, uuid.UUID(DEVICE_ID), 60)
    pipeline.load.assert_awaited()
    row = await _health_row()
    assert (row.last_status, row.consecutive_failures) == ("HEALTHY", 0)
    # login, status, logout
    assert await _run_count() == 3


# --- the wiring applies: wiring_switch_read_failure ------------------------------


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


class _Wiring:
    """A stub reader whose switches carry `flag`, and the driver seams patched: the
    loader as an AsyncMock and the sandbox as a recorder."""

    def __init__(self, flag: dict):
        switches = {
            SW_L1: _device(SW_L1, "Layer 1 Switch", flag),
            SW_L2: _device(SW_L2, "Layer 2 Switch", flag),
            SW_L3: _device(SW_L3, "Layer 3 Switch", flag),
            SW_L3_B: _device(SW_L3_B, "Layer 3 Switch", flag),
        }
        self.reader = StubUpstreamReader(
            devices=lambda key: (
                switches.get(str(key))
                or {"id": str(key), "name": "dut", "connection_type": "Server", "field_data": {}}
            ),
            templates=always({"id": TEMPLATE_ID, "name": "t", "sections": []}),
            latest_configs=always(None),
            fork_intents=always([]),
        )
        self.load = AsyncMock(return_value="/tmp/driver")
        self.calls: list[str] = []

        def execute(driver_path, action, context, **kwargs):
            self.calls.append(action)
            return {"success": True, "output": {"result": True}, "error": None}

        self._patches = [
            patch("app.services.driver_loader.load_driver", new=self.load),
            patch(
                "app.services.driver_loader.get_driver_metadata",
                new=AsyncMock(return_value={"supports_vrf": True}),
            ),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
            patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
        ]

    def __enter__(self):
        self._stack = ExitStack()
        for p in self._patches:
            self._stack.enter_context(p)
        return self

    def __exit__(self, *exc):
        self._stack.close()

    def assert_not_reached(self):
        self.load.assert_not_called()
        assert self.calls == []


def _assert_pinned(rows, layer: str, switch_id: str) -> None:
    reason = wiring_field_data_withheld_reason(layer, switch_id)
    assert rows
    for row in rows:
        assert (row.status, row.last_error, row.attempts) == ("FAILED", reason, 0)
        assert not is_retryable_failure(row.last_error)


async def _rows(model):
    async with TestSessionLocal() as s:
        return (await s.execute(select(model))).scalars().all()


async def _seed_l1_active():
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES_ID),
                switch_device_id=uuid.UUID(SW_L1),
                port_a="0/0/3",
                port_b="0/0/4",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()


async def _apply_l1(wiring: _Wiring):
    await _apply_wiring_pairs(
        RES_ID,
        {SW_L1: [("0/0/3", "0/0/4", None)]},
        {SW_L1: [("0/0/1", "0/0/2", None)]},
        [],
        wiring.reader,
        _db_session_factory(),
    )


async def test_l1_pins_a_withheld_switchs_build_and_release_with_no_driver_load():
    """The release row stays where it was believed live (not torn down, not driven),
    and the build is never connected; neither counts an attempt."""
    await _seed_l1_active()
    with _Wiring(WITHHELD) as wiring:
        await _apply_l1(wiring)
    wiring.assert_not_reached()
    rows = await _rows(L1ConnectionAssignment)
    assert {(r.port_a, r.intended) for r in rows} == {("0/0/1", "ACTIVE"), ("0/0/3", "RELEASED")}
    _assert_pinned(rows, "l1", SW_L1)


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_l1_drives_the_same_switch_when_nothing_is_withheld(flag):
    await _seed_l1_active()
    with _Wiring(flag) as wiring:
        await _apply_l1(wiring)
    wiring.load.assert_awaited()
    assert {"connect_ports", "disconnect_ports"} <= set(wiring.calls)
    rows = {r.port_a: r.status for r in await _rows(L1ConnectionAssignment)}
    assert rows == {"0/0/1": "ACTIVE", "0/0/3": "RELEASED"}


async def _seed_l2(defined: bool):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[SW_L2] if defined else [],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        s.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(RES_ID),
                vlan_assignment_id=va.id,
                switch_device_id=uuid.UUID(SW_L2),
                port="0/0/9",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()
        return va.id


async def _apply_l2(wiring: _Wiring, va_id, *, removes=True):
    def item(port):
        return {
            "switch_device_id": SW_L2,
            "port": port,
            "vlan_assignment_id": va_id,
            "vlan_id": 100,
        }

    await _apply_l2_memberships(
        RES_ID,
        [item("0/0/9")] if removes else [],
        [item("0/0/1")],
        wiring.reader,
        _db_session_factory(),
    )


async def test_l2_pins_a_withheld_switchs_add_and_remove_with_no_driver_load():
    va = await _seed_l2(defined=True)
    with _Wiring(WITHHELD) as wiring:
        await _apply_l2(wiring, va)
    wiring.assert_not_reached()
    rows = await _rows(L2PortAssignment)
    assert {(r.port, r.intended) for r in rows} == {("0/0/1", "ACTIVE"), ("0/0/9", "RELEASED")}
    _assert_pinned(rows, "l2", SW_L2)


async def test_l2_vlan_definition_on_a_withheld_switch_parks_the_add_with_no_driver_load():
    """The create_vlan pass (`_run_vlan_definition_op`) judges the same switch read, and
    the dependent add is parked under the pinned reason as it is, not as a retryable
    `create_vlan failed` text."""
    va = await _seed_l2(defined=False)
    with _Wiring(WITHHELD) as wiring:
        await _apply_l2(wiring, va, removes=False)
    wiring.assert_not_reached()
    rows = [r for r in await _rows(L2PortAssignment) if r.port == "0/0/1"]
    _assert_pinned(rows, "l2", SW_L2)
    async with TestSessionLocal() as s:
        assert (await s.get(VlanAssignment, va)).defined_switch_ids == []


@pytest.mark.parametrize("defined", [True, False], ids=["defined", "define-first"])
@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_l2_drives_the_same_switch_when_nothing_is_withheld(flag, defined):
    va = await _seed_l2(defined=defined)
    with _Wiring(flag) as wiring:
        await _apply_l2(wiring, va, removes=defined)
    wiring.load.assert_awaited()
    assert "add_to_vlan" in wiring.calls
    if not defined:
        assert "create_vlan" in wiring.calls
    statuses = {r.port: r.status for r in await _rows(L2PortAssignment)}
    assert statuses["0/0/1"] == "ACTIVE"


async def _seed_l3_active(switch_id):
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(switch_id),
                routes=ROUTES,
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()


async def _apply_l3(wiring: _Wiring):
    await _apply_l3_adjacency(
        RES_ID,
        [{"device_id": SW_L3_B, "routes": ROUTES}],
        [{"device_id": SW_L3, "routes": ROUTES}],
        wiring.reader,
        _db_session_factory(),
    )


async def test_l3_pins_a_withheld_switchs_provision_and_deprovision_with_no_driver_load():
    await _seed_l3_active(SW_L3_B)
    with _Wiring(WITHHELD) as wiring:
        await _apply_l3(wiring)
    wiring.assert_not_reached()
    rows = {str(r.device_id): r for r in await _rows(RouteAssignment)}
    assert (rows[SW_L3].intended, rows[SW_L3_B].intended) == ("ACTIVE", "RELEASED")
    _assert_pinned([rows[SW_L3]], "l3", SW_L3)
    _assert_pinned([rows[SW_L3_B]], "l3", SW_L3_B)


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_l3_drives_the_same_switch_when_nothing_is_withheld(flag):
    await _seed_l3_active(SW_L3_B)
    with _Wiring(flag) as wiring:
        await _apply_l3(wiring)
    wiring.load.assert_awaited()
    statuses = {str(r.device_id): r.status for r in await _rows(RouteAssignment)}
    assert statuses == {SW_L3: "ACTIVE", SW_L3_B: "RELEASED"}


VRF_ROUTES = [{**ROUTES[0], "virtual_router": "blue", "validated_config_version_id": None}]


async def test_the_l3_vrf_gate_refuses_a_withheld_switch_with_no_driver_load():
    """The gate's capability check loads the switch's driver before the apply does; for
    a withheld switch it loads nothing and answers the apply's own pinned reason."""
    with _Wiring(WITHHELD) as wiring:
        clean, reason = await _gate_l3_drive_routes(
            SW_L3, VRF_ROUTES, wiring.reader, _db_session_factory(), wired_ports={"eth0"}
        )
    wiring.assert_not_reached()
    assert (clean, reason) == ([], wiring_field_data_withheld_reason("l3", SW_L3))


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_the_l3_vrf_gate_loads_the_same_switchs_driver_when_nothing_is_withheld(flag):
    with _Wiring(flag) as wiring:
        _clean, reason = await _gate_l3_drive_routes(
            SW_L3, VRF_ROUTES, wiring.reader, _db_session_factory(), wired_ports={"eth0"}
        )
    wiring.load.assert_awaited()
    # Past the capability check: the switch has no config version here, so the
    # re-validation refuses it as unconfigured, a reason of its own.
    assert reason == "l3_switch_unconfigured"


async def _seed_l3_failed_build(switch_id, attempts):
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(switch_id),
                routes=ROUTES,
                status="FAILED",
                intended="ACTIVE",
                attempts=attempts,
                last_error="boom",
            )
        )
        await s.commit()


async def _retry_tick_with_vrf_intent(wiring: _Wiring):
    """One retry tick over a FAILED build row whose switch is adjacent and carries VRF
    routing intent, so the tick drives it through the drive gate's capability check."""
    from app.services.wiring_retry_service import run_wiring_retry_tick

    wire = {
        "device_a_id": str(uuid.UUID(int=7)),
        "port_a": "eth0",
        "device_b_id": SW_L3,
        "port_b": "eth0",
        "layer": "L1",
        "physical_connection_id": str(uuid.uuid4()),
        "edge_key": None,
    }
    reader = wiring.reader.replace(
        fork_intents=always(ForkIntent([wire], {SW_L3: VRF_ROUTES})),
    )
    return await run_wiring_retry_tick(_db_session_factory(), reader=reader)


async def test_the_retry_tick_records_a_withheld_switch_with_no_attempt_counted():
    """WIRE-DRIVER-9 in the tick: the gate refuses the withheld switch with its pinned
    reason and the row is recorded with no attempt added and no driver load."""
    await _seed_l3_failed_build(SW_L3, attempts=2)
    with _Wiring(WITHHELD) as wiring:
        await _retry_tick_with_vrf_intent(wiring)
    wiring.assert_not_reached()
    [row] = await _rows(RouteAssignment)
    reason = wiring_field_data_withheld_reason("l3", SW_L3)
    assert (row.status, row.intended, row.last_error, row.attempts) == (
        "FAILED",
        "ACTIVE",
        reason,
        2,
    )


@pytest.mark.parametrize("flag", NOT_WITHHELD, ids=["false", "missing"])
async def test_the_retry_tick_counts_the_attempt_of_another_gate_refusal(flag):
    """The same tick on the same switch with nothing withheld passes the capability
    check and is refused by the re-validation (no config version here): an ordinary
    gate refusal, which counts this tick's attempt."""
    await _seed_l3_failed_build(SW_L3, attempts=2)
    with _Wiring(flag) as wiring:
        await _retry_tick_with_vrf_intent(wiring)
    wiring.load.assert_awaited()
    [row] = await _rows(RouteAssignment)
    assert (row.status, row.last_error, row.attempts) == ("FAILED", "l3_switch_unconfigured", 3)
