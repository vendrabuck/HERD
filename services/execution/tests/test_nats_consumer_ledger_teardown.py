"""Unit tests for the ledger-driven terminal teardown (ADR 0009 phase 6, issue #416).

Terminal transitions (cancelled/completed/failed) release a reservation's applied wiring
from the three ledgers (l1_connection_assignments, l2_port_assignments + vlan_assignments,
route_assignments) instead of resolving teardown work from the device set. The pass reuses
the shared apply functions, so a driver failure lands a FAILED intended-RELEASED row
(retryable, discharging the issue #244 posture), the L2 allocation is freed when its last
membership leaves, and the issue #20 pinned route set is removed verbatim. These tests seed
ACTIVE rows across all three ledgers, drive the terminal path, and assert the release plus
the freeze ordering, mirroring the test_nats_consumer_l2_reconcile.py fixtures.
"""

import json
import logging
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import (
    _teardown_from_ledgers,
    handle_reservation_event,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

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


SW_L1 = str(uuid.uuid4())
SW_L2 = str(uuid.uuid4())
SW_L3 = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
FABRIC = uuid.uuid4()

TEMPLATE_DATA = {"id": "tmpl-1", "name": "Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}
ROUTES = [{"destination": "10.9.0.0/24", "next_hop": "192.168.1.1", "interface": "eth1"}]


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
    SW_L1: _dev(SW_L1, "Layer 1 Switch", "L1"),
    SW_L2: _dev(SW_L2, "Layer 2 Switch", "L2"),
    SW_L3: _dev(SW_L3, "Layer 3 Switch", "L3"),
}


async def _device_fetch(device_id, client=None):
    return DEVICES.get(str(device_id))


def _recorder(fail=None):
    """(execute_fn, calls): calls records the driver action; `fail` is a set of actions
    whose sandbox op returns success=False."""
    fail = fail or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        calls.append(action)
        if action in fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _inventory(**tables):
    """The stub reader for inventory's switch and template reads; `tables` adds or
    replaces one."""
    return StubUpstreamReader(
        **{"devices": _device_fetch, "templates": always(TEMPLATE_DATA), **tables}
    )


def _driver_patches(execute_fn):
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]


def _event_patches(execute_fn):
    """Driver patches plus the terminal-path best-effort side effects (health tiers and
    dynamic teardown) mocked out so a full handle_reservation_event stays hermetic."""
    return _driver_patches(execute_fn) + [
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new=AsyncMock(),
        ),
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new=AsyncMock(),
        ),
    ]


async def _seed_l1(port_a="0/0/1", port_b="0/0/2", status="ACTIVE"):
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES_ID),
                switch_device_id=uuid.UUID(SW_L1),
                port_a=port_a,
                port_b=port_b,
                status=status,
                intended="ACTIVE",
            )
        )
        await s.commit()


async def _seed_l2(port="0/0/5", vlan_id=100, defined=(), created=()):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=[SW_L2],
            defined_switch_ids=list(defined),
            created_switch_ids=list(created),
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
                port=port,
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()
        return va.id


async def _seed_l3(routes=None):
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(SW_L3),
                routes=routes if routes is not None else ROUTES,
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()


async def _statuses(model):
    async with TestSessionLocal() as s:
        rows = (
            (await s.execute(select(model).where(model.reservation_id == uuid.UUID(RES_ID))))
            .scalars()
            .all()
        )
        return [r.status for r in rows]


async def _wiring_state():
    async with TestSessionLocal() as s:
        return (
            await s.execute(
                select(ReservationWiringState).where(
                    ReservationWiringState.reservation_id == uuid.UUID(RES_ID)
                )
            )
        ).scalar_one_or_none()


async def _teardown(execute_fn):
    with ExitStack() as stack:
        for p in _driver_patches(execute_fn):
            stack.enter_context(p)
        ctx = _inventory()
        await _teardown_from_ledgers(RES_ID, ctx, _db_session_factory())


def _make_event(event_type):
    return {
        "event": event_type,
        "reservation_id": RES_ID,
        "user_id": USER_ID,
        "device_ids": ["dut-1"],
    }


async def _handle(event_type, execute_fn):
    with ExitStack() as stack:
        for p in _event_patches(execute_fn):
            stack.enter_context(p)
        await handle_reservation_event(
            _make_event(event_type), _db_session_factory(), reader=_inventory()
        )


# --- full three-layer teardown through the terminal handler ---


@pytest.mark.parametrize(
    "event_type", ["reservation.cancelled", "reservation.completed", "reservation.failed"]
)
async def test_terminal_event_releases_all_three_ledgers(event_type):
    """A reservation with ACTIVE rows in all three ledgers releases every row, frees the
    orphaned VLAN allocation, drives the three release driver calls, and freezes."""
    await _seed_l1()
    await _seed_l2()
    await _seed_l3()

    execute_fn, calls = _recorder()
    await _handle(event_type, execute_fn)

    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(VlanAssignment) == ["RELEASED"], "last membership frees the allocation"
    assert await _statuses(RouteAssignment) == ["RELEASED"]

    assert "disconnect_ports" in calls
    assert "remove_from_vlan" in calls
    assert "remove_route" in calls

    state = await _wiring_state()
    assert state is not None and state.frozen is True


@pytest.mark.parametrize(
    "event_type", ["reservation.cancelled", "reservation.completed", "reservation.failed"]
)
async def test_terminal_event_none_reservation_id_warns_and_skips(event_type, caplog):
    """Pins the fixed behavior (issue #455): the terminal branch now mirrors
    handle_wiring_changed's missing-field guard. A terminal event with a None
    reservation_id logs a warning naming the event type and returns without raising,
    instead of letting `str(None)` flow into _teardown_from_ledgers where
    uuid.UUID("None") raised a bare ValueError; that ValueError fell into
    process_reservation_message's generic `except Exception` branch, which NAKs for
    redelivery, burning all max_deliver redeliveries before the DLQ. This test pins
    the handler-level warn-and-return; it does not exercise the outer NATS message loop.
    """
    execute_fn, calls = _recorder()
    event = {
        "event": event_type,
        "reservation_id": None,
        "user_id": USER_ID,
        "device_ids": ["dut-1"],
    }
    with ExitStack() as stack:
        for p in _event_patches(execute_fn):
            stack.enter_context(p)
        with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
            await handle_reservation_event(event, _db_session_factory(), reader=_inventory())

    assert calls == [], "the guard returns before any driver call"
    assert any(
        event_type in record.message and "reservation_id" in record.message
        for record in caplog.records
    ), "warning must name the event type"


async def test_empty_ledgers_noop_without_driver_calls():
    """A reservation with nothing applied tears down with no driver call at all."""
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)
    assert calls == []


async def test_partial_ledger_only_l2_tears_down_cleanly():
    """Only L2 rows present: the membership leaves, its allocation is freed, and neither
    the L1 nor L3 apply is driven (no login even)."""
    await _seed_l2()
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(VlanAssignment) == ["RELEASED"]
    assert "remove_from_vlan" in calls
    assert "disconnect_ports" not in calls
    assert "remove_route" not in calls


async def test_partial_ledger_only_l3_pin_tears_down_cleanly():
    """Only an L3 pin present: remove_route runs and the pin releases; L1/L2 untouched."""
    await _seed_l3()
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    assert await _statuses(RouteAssignment) == ["RELEASED"]
    assert "remove_route" in calls
    assert "disconnect_ports" not in calls
    assert "remove_from_vlan" not in calls


async def test_teardown_scoped_to_the_reservation():
    """Another reservation's ACTIVE rows are untouched by this reservation's teardown.

    Re-expresses the retired legacy pin (test_l1_failed_teardown_ignores_other_
    reservations_connects) against the ledger path: the release query is scoped by
    reservation_id, so a shared switch keeps serving its other tenants.
    """
    other_res = uuid.uuid4()
    await _seed_l1()
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=other_res,
                switch_device_id=uuid.UUID(SW_L1),
                port_a="0/0/7",
                port_b="0/0/8",
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()

    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    async with TestSessionLocal() as s:
        other_rows = (
            (
                await s.execute(
                    select(L1ConnectionAssignment).where(
                        L1ConnectionAssignment.reservation_id == other_res
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [r.status for r in other_rows] == ["ACTIVE"]
    assert calls.count("disconnect_ports") == 1


async def test_redelivered_terminal_event_is_idempotent():
    """A redelivered terminal event tears down nothing more: the first delivery released
    every row, so the second finds empty ACTIVE ledgers and drives zero driver calls.
    Re-expresses the retired legacy pin (test_l1_failed_teardown_redelivery_is_idempotent)
    at the ledger level, where released-state idempotency replaces the dedupe-key guard."""
    await _seed_l1()
    await _seed_l2()
    await _seed_l3()

    execute_fn, calls = _recorder()
    await _handle("reservation.failed", execute_fn)
    first_calls = list(calls)
    assert "disconnect_ports" in first_calls

    await _handle("reservation.failed", execute_fn)
    assert calls == first_calls, "a redelivered terminal event must drive no further teardown"
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]


async def test_teardown_upstream_error_naks_and_keeps_rows_active():
    """An UPSTREAM transient (inventory unreachable while resolving the switch) raises
    for a NAK and leaves the ledger rows ACTIVE, so the redelivery retries the teardown.
    Re-expresses the retired legacy keeps-rows-active-on-transient pin at the ledger
    level: a transient is not a driver failure, so no FAILED row is written either."""
    from app.services.wiring.upstream import TransientUpstreamError

    await _seed_l1()
    execute_fn, _calls = _recorder()

    with ExitStack() as stack:
        for p in _driver_patches(execute_fn):
            stack.enter_context(p)
        ctx = _inventory(devices=always(TransientUpstreamError("inventory 503")))
        with pytest.raises(TransientUpstreamError):
            await _teardown_from_ledgers(RES_ID, ctx, _db_session_factory())

    assert await _statuses(L1ConnectionAssignment) == ["ACTIVE"]


# --- driver failure lands a retryable FAILED intended-RELEASED row ---


async def test_l1_teardown_driver_failure_lands_failed_intended_released():
    """A disconnect that the driver reports failed lands a FAILED row tagged intended
    RELEASED (not a silently stranded ACTIVE row), and never raises (no NAK)."""
    await _seed_l1()
    execute_fn, _calls = _recorder(fail={"disconnect_ports"})
    await _teardown(execute_fn)

    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "RELEASED"

    # The row is hardware-retryable (a driver failure, not an unresolvable-intent reason).
    from app.services.wiring_retry_service import is_retryable_failure

    assert is_retryable_failure(rows[0].last_error) is True


async def test_l3_teardown_driver_failure_keeps_pin_and_lands_failed_released():
    """A failed remove_route keeps the route pin (issue #20: a pin releases only after
    clean removal) and records it FAILED intended RELEASED for the retry channel."""
    await _seed_l3()
    execute_fn, _calls = _recorder(fail={"remove_route"})
    await _teardown(execute_fn)

    async with TestSessionLocal() as s:
        rows = (await s.execute(select(RouteAssignment))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "RELEASED"
    assert rows[0].routes == ROUTES, "the pinned set survives the failure verbatim"


async def test_failed_teardown_row_converges_on_manual_retry():
    """After a failed L1 disconnect lands a FAILED intended-RELEASED row, a manual retry
    with the knob cleared converges it to RELEASED, exercising the phase-3 direction-scoped
    retry on the ledger-driven teardown path."""
    await _seed_l1()
    execute_fn, _calls = _recorder(fail={"disconnect_ports"})
    await _teardown(execute_fn)
    # Freeze the reservation (as the terminal handler does): a RELEASE-direction row must
    # still retry while frozen (phase 3).
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
        await s.commit()

    ok_fn, _c = _recorder()  # knob cleared: disconnect now succeeds
    from app.services.wiring_retry_service import reattempt_reservation

    with ExitStack() as stack:
        for p in _driver_patches(ok_fn):
            stack.enter_context(p)
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=_inventory())

    outcomes = {o["outcome"] for o in result["results"]}
    assert "released" in outcomes
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]


# --- action_succeeded_for_reservation is retired (ADR 0009 phase 7 tombstone) ---


def test_action_succeeded_for_reservation_is_removed():
    """The legacy applied-state helper had no live caller after the ledger-driven
    teardown landed, so ADR 0009 phase 7 deleted it. The ledger teardown reads the
    ACTIVE ledgers directly (the ACTIVE row IS the applied set); pin its absence so a
    reintroduction is caught."""
    from app.services import execution_service

    assert not hasattr(execution_service, "action_succeeded_for_reservation")


# --- freeze ordering ---


async def test_freeze_lands_before_teardown_releases():
    """The terminal handler sets frozen BEFORE it releases the ledgers (issue #461): at
    freeze time the L1 row is still ACTIVE, and the teardown then releases it anyway
    (the pass is not frozen-gated). Replaces the pre-#461 teardown-then-freeze pin: the
    old order left a window where the same-process auto-retry tick, gated on frozen at
    selection only, rebuilt a FAILED row mid-teardown and stranded it ACTIVE forever."""
    await _seed_l1()
    seen_status = {}

    from app.services import l1_assignment_service as l1svc

    real_freeze = l1svc.freeze_reservation_wiring

    async def _spy_freeze(db, reservation_id):
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
            seen_status["at_freeze"] = [r.status for r in rows]
        return await real_freeze(db, reservation_id)

    execute_fn, _calls = _recorder()
    with ExitStack() as stack:
        for p in _event_patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "app.services.l1_assignment_service.freeze_reservation_wiring",
                new=AsyncMock(side_effect=_spy_freeze),
            )
        )
        await handle_reservation_event(
            _make_event("reservation.cancelled"), _db_session_factory(), reader=_inventory()
        )

    assert seen_status["at_freeze"] == ["ACTIVE"], "frozen must be set before any release"
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"], (
        "the teardown still releases the row after the freeze (the pass is not frozen-gated)"
    )
    state = await _wiring_state()
    assert state is not None and state.frozen is True


async def test_frozen_is_durable_before_first_teardown_driver_call():
    """The frozen flag is committed before the first teardown driver call fires (issue
    #461): the retry tick's direction-scoped build skip can only cover the teardown
    window if the freeze is already durable when the window opens."""
    await _seed_l1()
    order = []

    from app.services import l1_assignment_service as l1svc

    real_freeze = l1svc.freeze_reservation_wiring

    async def _spy_freeze(db, reservation_id):
        result = await real_freeze(db, reservation_id)
        order.append("freeze")
        return result

    def execute_fn(driver_path, action, context, **kwargs):
        order.append(action)
        return SUCCESS_RESULT

    with ExitStack() as stack:
        for p in _event_patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "app.services.l1_assignment_service.freeze_reservation_wiring",
                new=AsyncMock(side_effect=_spy_freeze),
            )
        )
        await handle_reservation_event(
            _make_event("reservation.completed"), _db_session_factory(), reader=_inventory()
        )

    assert "disconnect_ports" in order
    assert order[0] == "freeze", f"freeze must precede every driver call, got order {order}"


async def test_freeze_failure_raises_and_blocks_teardown():
    """A freeze write failure propagates (the consumer NAKs and redelivers the whole
    idempotent terminal handling) and the ledger teardown does NOT run unfrozen: tearing
    down without a durable freeze would reopen the issue #461 race."""
    await _seed_l1()
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _event_patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "app.services.l1_assignment_service.freeze_reservation_wiring",
                new=AsyncMock(side_effect=RuntimeError("db down")),
            )
        )
        teardown_mock = stack.enter_context(
            patch("app.services.nats_consumer._teardown_from_ledgers", new_callable=AsyncMock)
        )
        with pytest.raises(RuntimeError):
            await handle_reservation_event(
                _make_event("reservation.cancelled"), _db_session_factory(), reader=_inventory()
            )

    teardown_mock.assert_not_awaited()
    assert calls == []
    assert await _statuses(L1ConnectionAssignment) == ["ACTIVE"], (
        "the ledger row survives untouched for the redelivery"
    )


async def test_teardown_not_blocked_by_preexisting_frozen():
    """The teardown pass is NOT gated by the frozen flag: even if a reservation is already
    frozen (a redelivery or a race), its ACTIVE ledger rows still release. The freeze gates
    late wiring_changed events and build retries, not the terminal teardown itself."""
    await _seed_l1()
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
        await s.commit()

    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert "disconnect_ports" in calls


# --- issue #1203: a 401 or 403 from inventory never pins the teardown rows ---
#
# These drive the REAL _fetch_device and _fetch_template through process_reservation_
# message (corroboration gate included) on an httpx MockTransport standing in for
# reservations and inventory, so the whole chain from inventory's answer to the NAK is
# exercised. During an INTERNAL_API_TOKEN rotation inventory answers 401 or 403 for a
# switch that EXISTS; before #1203 the helpers read that as "not found" and the layers
# pinned every row on the switch with WIRING_UNRESOLVABLE_REASON and 0 attempts, which
# no channel drives on an ended reservation (#1199).

_LAYER_SWITCH = {"L1": SW_L1, "L2": SW_L2, "L3": SW_L3}
_LAYER_MODELS = {
    "L1": (L1ConnectionAssignment,),
    "L2": (L2PortAssignment, VlanAssignment),
    "L3": (RouteAssignment,),
}
_LAYER_ORDER = ["L1", "L2", "L3"]


def _layer_device(device_id, ctype, layer):
    body = _dev(device_id, ctype, layer)
    body["template_id"] = f"tmpl-{layer}"
    return body


_INVENTORY_DEVICES = {
    SW_L1: _layer_device(SW_L1, "Layer 1 Switch", "L1"),
    SW_L2: _layer_device(SW_L2, "Layer 2 Switch", "L2"),
    SW_L3: _layer_device(SW_L3, "Layer 3 Switch", "L3"),
}


def _stack_transport(denied: dict, unexpected: list):
    """MockTransport answering reservations' corroboration GET with CANCELLED and
    inventory's device and template reads from the tables above; a path in `denied`
    is answered with its status instead. Any other request is recorded in
    `unexpected` (asserted empty) and answered 404."""
    from app.config import settings

    reservations_path = httpx.URL(f"{settings.reservations_service_url}/internal/{RES_ID}").path
    inventory_host = httpx.URL(settings.inventory_service_url).host

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in denied:
            return httpx.Response(denied[path], json={"detail": "Invalid internal token"})
        if path == reservations_path:
            return httpx.Response(200, json={"id": RES_ID, "status": "CANCELLED"})
        if request.url.host == inventory_host:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "devices" and parts[2] == "internal":
                if parts[1] in _INVENTORY_DEVICES:
                    return httpx.Response(200, json=_INVENTORY_DEVICES[parts[1]])
            if len(parts) == 3 and parts[0] == "templates" and parts[2] == "internal":
                return httpx.Response(200, json={"id": parts[1], "name": "T", "sections": []})
        unexpected.append((request.method, str(request.url)))
        return httpx.Response(404, json={"detail": "unexpected request"})

    return httpx.MockTransport(handler)


async def _ledger_snapshot(models):
    """Every column of every row of `models` for this reservation, in id order."""
    snap = {}
    async with TestSessionLocal() as s:
        for model in models:
            rows = (
                (
                    await s.execute(
                        select(model)
                        .where(model.reservation_id == uuid.UUID(RES_ID))
                        .order_by(model.id)
                    )
                )
                .scalars()
                .all()
            )
            snap[model.__name__] = [
                {col.key: getattr(row, col.key) for col in model.__mapper__.column_attrs}
                for row in rows
            ]
    return snap


async def _deliver_cancelled(
    denied: dict, unexpected: list, execute_fn, num_delivered: int, dynamic_teardown=None
):
    """Deliver one reservation.cancelled message through process_reservation_message
    with the real handler and the real fetch helpers; return (result, msg). The dynamic
    teardown is stubbed (`dynamic_teardown`, a fresh AsyncMock when not given)."""
    from app.services.nats_consumer import process_reservation_message

    real_client = httpx.AsyncClient
    transport = _stack_transport(denied, unexpected)

    def _client(*args, **kwargs):
        return real_client(transport=transport)

    msg = MagicMock()
    msg.data = json.dumps(_make_event("reservation.cancelled")).encode()
    msg.metadata = SimpleNamespace(num_delivered=num_delivered)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()

    with ExitStack() as stack:
        stack.enter_context(patch("app.services.nats_consumer.httpx.AsyncClient", new=_client))
        stack.enter_context(
            patch(
                "app.services.driver_loader.load_driver",
                new=AsyncMock(return_value="/tmp/driver"),
            )
        )
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
        )
        stack.enter_context(
            patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock())
        )
        stack.enter_context(
            patch(
                "app.services.nats_consumer._execute_dynamic_teardown",
                new=dynamic_teardown if dynamic_teardown is not None else AsyncMock(),
            )
        )
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )
    js.publish.assert_not_awaited()
    return result, msg


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("resource", ["device", "template"])
@pytest.mark.parametrize("layer", _LAYER_ORDER)
async def test_teardown_inventory_auth_error_naks_and_never_pins(layer, resource, status, caplog):
    """Issue #1203: inventory answering 401 or 403 for an existing switch (or its
    template) during a terminal teardown NAKs the message with the backoff delay, leaves
    the ACTIVE rows of that layer and of every later layer exactly as they were (every
    column), writes WIRING_UNRESOLVABLE_REASON nowhere, keeps the wiring frozen, and a
    redelivery once inventory answers 200 drives the release of those layers and
    releases every row. Layers ahead of the failing one release on the first delivery
    (the pass runs L1, then L2, then L3).

    The rows seeded here are all ACTIVE. A FAILED intended-ACTIVE L3 pin is a different
    case by design (#1001): teardown parks it intended RELEASED before the switch is
    read, so the NAKed delivery changes it and the release-direction retry tick finishes
    it; that is the same as a 5xx and is not what this test pins."""
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS, WIRING_UNRESOLVABLE_REASON
    from app.services.wiring.upstream import TransientUpstreamError

    await _seed_l1()
    await _seed_l2()
    await _seed_l3()
    untouched_layers = _LAYER_ORDER[_LAYER_ORDER.index(layer) :]
    untouched_models = [m for name in untouched_layers for m in _LAYER_MODELS[name]]
    before = await _ledger_snapshot(untouched_models)

    switch_id = _LAYER_SWITCH[layer]
    denied_path = (
        f"/devices/{switch_id}/internal"
        if resource == "device"
        else f"/templates/tmpl-{layer}/internal"
    )
    unexpected: list = []
    execute_fn, calls = _recorder()

    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        result, msg = await _deliver_cancelled({denied_path: status}, unexpected, execute_fn, 1)

    assert result == "nak"
    nak_records = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert len(nak_records) == 1
    cause = nak_records[0].exc_info[1]
    assert isinstance(cause, TransientUpstreamError)
    what = f"fetch device {switch_id}" if resource == "device" else f"fetch template tmpl-{layer}"
    assert str(cause) == f"{what}: upstream {status}"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    assert await _ledger_snapshot(untouched_models) == before
    for model in (L1ConnectionAssignment, L2PortAssignment, RouteAssignment):
        async with TestSessionLocal() as s:
            errors = (await s.execute(select(model.last_error))).scalars().all()
        assert not any(e and e.startswith(WIRING_UNRESOLVABLE_REASON) for e in errors), (
            model.__name__,
            errors,
        )
    release_actions = {"L1": "disconnect_ports", "L2": "remove_from_vlan", "L3": "remove_route"}
    for name in untouched_layers:
        assert release_actions[name] not in calls, f"{name} must not be driven on a denied read"
    ahead_layers = _LAYER_ORDER[: _LAYER_ORDER.index(layer)]
    for name in ahead_layers:
        assert release_actions[name] in calls, f"{name} is ahead of the denied read"
        for model in _LAYER_MODELS[name]:
            assert await _statuses(model) == ["RELEASED"], model.__name__
    state = await _wiring_state()
    assert state is not None and state.frozen is True, "the freeze outlives the NAK"

    # Redelivery: inventory answers again, so the same event releases every row.
    calls_before_redelivery = len(calls)
    result, msg = await _deliver_cancelled({}, unexpected, execute_fn, 2)

    assert result == "ack"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(VlanAssignment) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]
    redelivery_calls = calls[calls_before_redelivery:]
    assert {a for a in redelivery_calls if a in release_actions.values()} == {
        release_actions[name] for name in untouched_layers
    }, "RELEASED alone does not prove the driver ran"
    assert unexpected == []


# --- issue #1215: a 401 or 403 from the corroboration check NAKs, never drops ---


@pytest.mark.parametrize("status", [401, 403])
async def test_cancelled_event_whose_check_is_refused_naks_then_tears_down(status, caplog):
    """Issue #1215: reservations answering the corroboration GET with 401 or 403 (an
    INTERNAL_API_TOKEN rotation) NAKs the reservation.cancelled with the backoff delay:
    no handler runs, so no freeze, no ledger change, no driver call, no dynamic
    teardown, and no `nats_event_unverified` ack. Before #1215 the check returned
    unverified and the event was ACKed and dropped, leaving the rows ACTIVE and the
    dynamic instances running on an ended reservation. The redelivery, once
    reservations answers 200 CANCELLED, runs the full teardown: every ledger row
    released through the driver and the dynamic teardown run."""
    from app.config import settings
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS
    from app.services.wiring.upstream import TransientUpstreamError

    await _seed_l1()
    await _seed_l2()
    await _seed_l3()
    all_models = [m for name in _LAYER_ORDER for m in _LAYER_MODELS[name]]
    before = await _ledger_snapshot(all_models)
    reservations_path = httpx.URL(f"{settings.reservations_service_url}/internal/{RES_ID}").path
    unexpected: list = []
    execute_fn, calls = _recorder()
    dynamic_teardown = AsyncMock()

    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        result, msg = await _deliver_cancelled(
            {reservations_path: status}, unexpected, execute_fn, 1, dynamic_teardown
        )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "nats_event_unverified" not in actions
    [nak] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert isinstance(nak.exc_info[1], TransientUpstreamError)
    assert str(nak.exc_info[1]) == f"verify reservation event: upstream {status}"
    assert await _ledger_snapshot(all_models) == before
    assert await _wiring_state() is None, "the handler never ran, so nothing froze"
    assert calls == []
    dynamic_teardown.assert_not_awaited()

    result, msg = await _deliver_cancelled({}, unexpected, execute_fn, 2, dynamic_teardown)

    assert result == "ack"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(VlanAssignment) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]
    assert {"disconnect_ports", "remove_from_vlan", "remove_route"} <= set(calls)
    state = await _wiring_state()
    assert state is not None and state.frozen is True
    dynamic_teardown.assert_awaited_once()
    assert unexpected == []


# --- an upstream read failing in the L2 apply's allocation-release tail (issue #1209) ---


async def test_teardown_release_tail_upstream_failure_releases_every_other_allocation(caplog):
    """The L2 apply ends with the orphaned-allocation release. Three allocations each
    lose their one membership in the teardown; B is also defined on a transit switch
    whose inventory read fails at its delete_vlan (the membership pass never reads that
    switch, so the failure surfaces only in the release tail). The read failure is
    caught for B alone: A and C are released and fully undefined, B is released with
    exactly the switch the delete did not reach still listed (its member switch, read
    and cached by the membership pass, is deleted and trimmed), one
    `vlan_delete_upstream_failed` line carries the class name only, the teardown goes
    on to L3 in the same pass, and another reservation's allocation on the same switches
    is untouched. Before #1209 the error escaped the L2 apply: the teardown raised
    before L3, and whichever of A and C came after B in the release stayed ACTIVE with
    no memberships."""
    from app.services.wiring.upstream import TransientUpstreamError
    from herd_common.logging import JSONFormatter

    upstream_text = "inventory answered 500: db password=hunter2 at 10.9.8.7"
    member = {name: str(uuid.uuid4()) for name in ("a", "b", "c")}
    transit_b = str(uuid.uuid4())
    devices = {
        **DEVICES,
        **{sid: _dev(sid, "Layer 2 Switch", f"L2-{n}") for n, sid in member.items()},
    }
    defined = {"a": [member["a"]], "b": [member["b"], transit_b], "c": [member["c"]]}
    ids = {}
    async with TestSessionLocal() as s:
        for n, vlan in (("a", 101), ("b", 102), ("c", 103)):
            va = VlanAssignment(
                reservation_id=uuid.UUID(RES_ID),
                fabric_id=uuid.uuid4(),
                vlan_id=vlan,
                switch_device_ids=list(defined[n]),
                defined_switch_ids=list(defined[n]),
                created_switch_ids=list(defined[n]),
                status="ACTIVE",
            )
            s.add(va)
            await s.flush()
            ids[n] = va.id
            s.add(
                L2PortAssignment(
                    reservation_id=uuid.UUID(RES_ID),
                    vlan_assignment_id=va.id,
                    switch_device_id=uuid.UUID(member[n]),
                    port="0/0/5",
                    status="ACTIVE",
                    intended="ACTIVE",
                )
            )
        # A foreign reservation's live allocation on the same switches: never touched.
        foreign = VlanAssignment(
            reservation_id=uuid.uuid4(),
            fabric_id=uuid.uuid4(),
            vlan_id=900,
            switch_device_ids=[member["b"], transit_b],
            defined_switch_ids=[member["b"], transit_b],
            created_switch_ids=[member["b"], transit_b],
            status="ACTIVE",
        )
        s.add(foreign)
        await s.commit()
        foreign_id = foreign.id
    await _seed_l3()

    async def _device(device_id, client=None):
        if str(device_id) == transit_b:
            raise TransientUpstreamError(upstream_text)
        return devices.get(str(device_id))

    calls: list[tuple[str, str]] = []

    def execute_fn(driver_path, action, context, **kwargs):
        calls.append((action, context.get("HERD_device_id")))
        return SUCCESS_RESULT

    with ExitStack() as stack:
        for p in _driver_patches(execute_fn):
            stack.enter_context(p)
        with caplog.at_level(logging.ERROR, logger="app.services.nats_consumer"):
            await _teardown_from_ledgers(RES_ID, _inventory(devices=_device), _db_session_factory())

    async with TestSessionLocal() as s:
        rows = {r.id: r for r in (await s.execute(select(VlanAssignment))).scalars().all()}
    for n in ("a", "b", "c"):
        assert rows[ids[n]].status == "RELEASED", f"allocation {n} is released"
    assert rows[ids["a"]].defined_switch_ids == []
    assert rows[ids["c"]].defined_switch_ids == []
    assert rows[ids["b"]].defined_switch_ids == [transit_b], (
        "only the switch the delete did not reach stays listed"
    )
    assert (rows[foreign_id].status, rows[foreign_id].defined_switch_ids) == (
        "ACTIVE",
        [member["b"], transit_b],
    )
    deletes = sorted(sid for action, sid in calls if action == "delete_vlan")
    assert deletes == sorted(member.values()), "no driver session on the unreadable switch"
    assert await _statuses(L2PortAssignment) == ["RELEASED"] * 3
    assert await _statuses(RouteAssignment) == ["RELEASED"], "the teardown went on to L3"
    assert ("remove_route", SW_L3) in calls

    (record,) = [
        r for r in caplog.records if getattr(r, "action", None) == "vlan_delete_upstream_failed"
    ]
    formatted = JSONFormatter("execution").format(record)
    payload = json.loads(formatted)
    assert payload["error_class"] == "TransientUpstreamError"
    assert payload["vlan_assignment_id"] == str(ids["b"])
    assert payload["switch_ids"] == [transit_b]
    for leaked in ("hunter2", "10.9.8.7", "inventory answered"):
        assert leaked not in formatted


# --- the terminal teardown deletes a VLAN only where HERD created it (issue #1769) ---


@pytest.mark.parametrize(
    ("created", "deletes"),
    [([SW_L2], ["delete_vlan"]), ([], [])],
    ids=["herd_created", "already_present"],
)
async def test_terminal_teardown_deletes_the_vlan_only_where_herd_created_it(created, deletes):
    """A cancelled reservation's VLAN, defined on SW_L2: the teardown removes the port
    HERD added either way, and deletes the VLAN only when HERD's create_vlan created it
    there. A VLAN that was on the switch before stays, and stays listed."""
    va_id = await _seed_l2(defined=[SW_L2], created=created)
    execute_fn, calls = _recorder()

    await _handle("reservation.cancelled", execute_fn)

    assert "remove_from_vlan" in calls
    assert [c for c in calls if c == "delete_vlan"] == deletes
    async with TestSessionLocal() as s:
        row = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.id == va_id))
        ).scalar_one()
    assert row.status == "RELEASED"
    assert (row.defined_switch_ids, row.created_switch_ids) == ([] if created else [SW_L2], [])


# --- an L1 key holding an ACTIVE and a FAILED row (issue #2009) ---
#
# Before #2029 the active-pair index covered ACTIVE rows only, so one (reservation,
# switch, pair) key could hold an ACTIVE row and a FAILED build beside it; since #2029 the
# one-live-row index refuses that, so the layouts are seeded below the guard
# (tests/_ledger_live_key_index.py). Each case runs with each row written
# first (the FAILED one also older with the smaller id), so no answer can come from the
# order the rows were written in, which is the order SQLite answers an unordered SELECT.


async def _seed_l1_active_and_failed_twin(active_first: bool) -> dict:
    """One L1 key holding an ACTIVE row and a FAILED build beside it, written in the
    given order; the FAILED one is the older with the smaller id when written first.
    Returns the two row ids by name. Since #2029 the one-live-row index refuses that
    key, so it is seeded below the guard, on the ledger as it stood before #2029."""
    await drop_live_key_indexes(test_engine)
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")
    rows = [("active", "ACTIVE", 0, None), ("failed", "FAILED", 2, "driver timeout")]
    if not active_first:
        rows.reverse()
    ids = {}
    async with TestSessionLocal() as s:
        for (name, status, attempts, err), (at, row_id) in zip(
            rows, [(t0, low), (t0 + timedelta(minutes=1), high)], strict=True
        ):
            s.add(
                L1ConnectionAssignment(
                    id=row_id,
                    reservation_id=uuid.UUID(RES_ID),
                    switch_device_id=uuid.UUID(SW_L1),
                    port_a="0/0/1",
                    port_b="0/0/2",
                    status=status,
                    intended="ACTIVE",
                    attempts=attempts,
                    last_error=err,
                    created_at=at,
                )
            )
            ids[name] = row_id
        await s.commit()
    return ids


async def _l1_row(row_id) -> tuple:
    async with TestSessionLocal() as s:
        r = await s.get(L1ConnectionAssignment, row_id)
        return (r.status, r.intended, r.attempts, r.last_error)


@pytest.mark.parametrize("active_first", [True, False], ids=["active-first", "failed-first"])
async def test_l1_teardown_of_a_key_with_an_active_and_a_failed_row_disconnects_the_active_row(
    active_first,
):
    """The release gate judges the ACTIVE row (the FAILED build beside it alone answers
    that nothing is connected), so the disconnect is driven; when it fails, the failure is
    written on the ACTIVE row, and the FAILED build (not parked: its key has an ACTIVE
    row) is left exactly as it was."""
    ids = await _seed_l1_active_and_failed_twin(active_first)

    execute_fn, calls = _recorder(fail={"disconnect_ports"})
    await _teardown(execute_fn)

    assert "disconnect_ports" in calls, "the gate answered nothing connected"
    async with TestSessionLocal() as s:
        active = await s.get(L1ConnectionAssignment, ids["active"])
        failed = await s.get(L1ConnectionAssignment, ids["failed"])
    assert (active.status, active.intended) == ("FAILED", "RELEASED")
    assert (failed.status, failed.intended, failed.attempts, failed.last_error) == (
        "FAILED",
        "ACTIVE",
        2,
        "driver timeout",
    )


@pytest.mark.parametrize("active_first", [True, False], ids=["active-first", "failed-first"])
async def test_l1_teardown_of_an_active_row_with_a_failed_twin_releases_it_and_goes_on(
    active_first,
):
    """The disconnect succeeds: the ACTIVE row's release takes the key's first row in
    KEY_ROW_ORDER, the ACTIVE row, and releases it; the FAILED build is left exactly as
    it was; and the teardown goes on to L2 and L3, whose removals are driven and whose
    rows end RELEASED. Before, the release read the key's one live row and raised
    MultipleResultsFound, which left the ACTIVE row ACTIVE over a disconnected pair and
    never reached L2 and L3."""
    ids = await _seed_l1_active_and_failed_twin(active_first)
    await _seed_l2()
    await _seed_l3()

    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    assert calls.count("disconnect_ports") == 1
    assert "remove_from_vlan" in calls
    assert "remove_route" in calls
    assert (await _l1_row(ids["active"]))[:2] == ("RELEASED", "RELEASED")
    assert await _l1_row(ids["failed"]) == ("FAILED", "ACTIVE", 2, "driver timeout")
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]


# Each layout: the two live rows of one key, (status, intended) in creation order, the
# number of removals the teardown drives for that key, and each row's end state.
TWO_LIVE_ROW_LAYOUTS = {
    "active-and-failed-build": (
        [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE")],
        1,
        [("RELEASED", "RELEASED"), ("FAILED", "ACTIVE")],
    ),
    "active-and-failed-release": (
        [("ACTIVE", "ACTIVE"), ("FAILED", "RELEASED")],
        1,
        [("RELEASED", "RELEASED"), ("FAILED", "RELEASED")],
    ),
    "two-failed-builds": (
        [("FAILED", "ACTIVE"), ("FAILED", "ACTIVE")],
        2,
        [("RELEASED", "RELEASED"), ("RELEASED", "RELEASED")],
    ),
    "two-failed-releases": (
        [("FAILED", "RELEASED"), ("FAILED", "RELEASED")],
        0,
        [("FAILED", "RELEASED"), ("FAILED", "RELEASED")],
    ),
}


@pytest.mark.parametrize("newest_first", [False, True], ids=["oldest-first", "newest-first"])
@pytest.mark.parametrize("layout", list(TWO_LIVE_ROW_LAYOUTS), ids=list(TWO_LIVE_ROW_LAYOUTS))
@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_teardown_over_a_key_with_two_live_rows_reaches_every_layer(
    layer, layout, newest_first
):
    """One L1 key (switch and pair) or one L2 key (switch, port, and allocation) holds two
    live rows, written in either order, beside one ACTIVE row on each other layer. The
    teardown raises nothing and reaches every layer: the other layers' removals are
    driven and their rows end RELEASED. On the key itself, a FAILED build beside an
    ACTIVE row is left as it is (WIRE-TEARDOWN-6), two FAILED builds are parked and each
    removed, and a FAILED release is left to the retry channels, as a single one is."""
    from datetime import datetime, timedelta, timezone

    rows, removals, ends = TWO_LIVE_ROW_LAYOUTS[layout]
    # Since #2029 the one-live-row index refuses such a key: seeded below the guard.
    await drop_live_key_indexes(test_engine)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    order = [1, 0] if newest_first else [0, 1]
    model = L1ConnectionAssignment if layer == "l1" else L2PortAssignment
    ids: list = [None, None]
    va_id = None
    if layer == "l1":
        await _seed_l2()
    else:
        await _seed_l1()
        async with TestSessionLocal() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(RES_ID),
                fabric_id=FABRIC,
                vlan_id=100,
                switch_device_ids=[SW_L2],
                status="ACTIVE",
            )
            s.add(va)
            await s.commit()
            va_id = va.id
    await _seed_l3()
    async with TestSessionLocal() as s:
        for i in order:
            status, intended = rows[i]
            key = (
                {"switch_device_id": uuid.UUID(SW_L1), "port_a": "0/0/1", "port_b": "0/0/2"}
                if layer == "l1"
                else {
                    "switch_device_id": uuid.UUID(SW_L2),
                    "port": "0/0/5",
                    "vlan_assignment_id": va_id,
                }
            )
            row = model(
                reservation_id=uuid.UUID(RES_ID),
                status=status,
                intended=intended,
                attempts=1 if status == "FAILED" else 0,
                last_error="driver timeout" if status == "FAILED" else None,
                created_at=t0 + timedelta(minutes=i),
                **key,
            )
            s.add(row)
            await s.flush()
            ids[i] = row.id
        await s.commit()

    execute_fn, calls = _recorder()
    await _teardown(execute_fn)

    own, other = ("disconnect_ports", "remove_from_vlan")
    if layer == "l2":
        own, other = other, own
    assert calls.count(own) == removals
    assert calls.count(other) == 1
    assert calls.count("remove_route") == 1
    async with TestSessionLocal() as s:
        got = [
            ((await s.get(model, row_id)).status, (await s.get(model, row_id)).intended)
            for row_id in ids
        ]
    assert got == ends
    other_model = L2PortAssignment if layer == "l1" else L1ConnectionAssignment
    assert await _statuses(other_model) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]


# --- an L1 key raced by two replicas, then torn down (issue #2029) ---


async def test_a_raced_l1_key_holds_one_row_and_its_teardown_reaches_every_layer():
    """Issue #2029, the issue's sequence through the consumer's real apply: two execution
    replicas handle one reservation's wiring at once; this one connects the pair while
    the other's connect of the same pair failed, and the other's failure write by key
    commits between this connect's reads and its insert. Before #2029 both inserts
    landed (the active-pair index covers ACTIVE rows only), the key held an ACTIVE row
    and a FAILED build, and on main before #2031 the terminal teardown raised
    MultipleResultsFound before L2 and L3. Now the insert of the connect's start is refused
    by the one-live-row index, its lost round starts the connect on the other replica's
    FAILED row, and the record flips that row ACTIVE, its attempts kept;
    the key holds that one row. A terminal event's teardown then
    disconnects it once, releases it, and goes on to L2 and L3, whose removals are
    driven and whose rows end RELEASED."""
    from app.services import wiring_step
    from app.services.l1_assignment_service import record_l1_failed
    from app.services.nats_consumer import _apply_wiring_pairs

    await _seed_l2()
    await _seed_l3()
    real_insert = wiring_step.insert_live_row
    raced = []

    async def insert_after_the_other_replica(db, row, what):
        if not raced:
            raced.append(row.status)
            async with TestSessionLocal() as other:
                await record_l1_failed(
                    other, RES_ID, SW_L1, "0/0/2", "0/0/1", 1, "boom", intended="ACTIVE"
                )
        return await real_insert(db, row, what)

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        for p in _driver_patches(execute_fn):
            stack.enter_context(p)
        stack.enter_context(
            patch.object(wiring_step, "insert_live_row", new=insert_after_the_other_replica)
        )
        await _apply_wiring_pairs(
            RES_ID,
            {},
            {SW_L1: [("0/0/1", "0/0/2", None)]},
            [],
            _inventory(),
            _db_session_factory(),
        )
    assert raced == ["FAILED"], "the start of the connect reached its insert"
    assert calls.count("connect_ports") == 1
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
    assert [(r.status, r.intended, r.attempts, r.last_error) for r in rows] == [
        ("ACTIVE", "ACTIVE", 1, None)
    ]

    execute_fn, calls = _recorder()
    await _handle("reservation.cancelled", execute_fn)
    assert calls.count("disconnect_ports") == 1
    assert "remove_from_vlan" in calls
    assert "remove_route" in calls
    assert await _statuses(L1ConnectionAssignment) == ["RELEASED"]
    assert await _statuses(L2PortAssignment) == ["RELEASED"]
    assert await _statuses(RouteAssignment) == ["RELEASED"]
