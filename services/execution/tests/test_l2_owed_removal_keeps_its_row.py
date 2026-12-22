"""Each L2 retry op names the row it was built from (issue #2125).

With two due rows of one port on two allocations (an owed removal beside a join, the
layout issue #2132 makes ordinary), every L2 retry op carries the id of the row it was
built from, so each op's claim and failure land on its own row; and the remove gate
judges the port's row on the removal's own allocation first.
"""

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_UNDO_PENDING_REMOVAL,
    TEARDOWN_PENDING_VLAN_REMOVAL,
)
from app.services.nats_consumer import WIRING_STALE_BUILD_REASON
from app.services.vlan_service import VLAN_MAX, _derive_vlan_id
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import no_retry_backoff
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


SW = str(uuid.uuid4())
DUT = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
OTHER_RES = str(uuid.uuid4())
FABRIC = uuid.uuid4()
PORT = "0/0/1"

# The number a fresh allocation of RES_ID takes (its preferred number, WIRE-VLAN-2), and
# a different number for the owed removal's allocation, so a drive of one cannot pass
# for the other. RES_ID is drawn per session, so both are derived, never literals.
PREFERRED_VLAN = _derive_vlan_id(RES_ID)
OLD_VLAN = PREFERRED_VLAN + 1 if PREFERRED_VLAN < VLAN_MAX else PREFERRED_VLAN - 1
OTHER_VLAN = next(n for n in (777, 778, 779) if n not in (PREFERRED_VLAN, OLD_VLAN))

SWITCH_DATA = {
    "id": SW,
    "name": "L2",
    "template_id": "tmpl-1",
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 2 Switch",
    "field_data": {"ip": "10.0.0.1"},
}
TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}
FAILURE = {"success": False, "output": None, "error": "boom", "duration_ms": 1}
WIRE = {
    "device_a_id": DUT,
    "port_a": "eth0",
    "device_b_id": SW,
    "port_b": PORT,
    "layer": "L1",
    "physical_connection_id": None,
    "edge_key": None,
}

# The reasons a row owing a removal carries: a plain failed leave (the issue's case), a
# parked stale build, a teardown park, a frozen join, and a lost join's owed undo.
OWED_REASONS = {
    "plain_leave": "remove_from_vlan failed: boom",
    "stale_build": WIRING_STALE_BUILD_REASON,
    "teardown": TEARDOWN_PENDING_VLAN_REMOVAL,
    "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
    "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
}


def _recorder(fail=lambda action, vlan: False):
    """(execute_fn, calls): calls records (action, port, vlan_id) per driver call; an
    (action, vlan) for which `fail` answers True gets a driver failure."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        return FAILURE if fail(action, mk.get("vlan_id")) else SUCCESS

    return execute_fn, calls


def _ops(calls):
    """The membership driver calls, an in-line retry's repeats collapsed into one."""
    out = []
    for c in calls:
        if c[0] in ("add_to_vlan", "remove_from_vlan") and (not out or out[-1] != c):
            out.append(c)
    return out


def _patches(execute_fn, fork_wires=None):
    async def _device(device_id, client=None):
        if str(device_id) == SW:
            return SWITCH_DATA
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
    )
    stack.enter_context(
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC))
    )
    stack.enter_context(no_retry_backoff())
    stack.reader = StubUpstreamReader(
        devices=_device,
        templates=always(TEMPLATE_DATA),
        fork_intents=always([WIRE] if fork_wires is None else fork_wires),
    )
    return stack


async def _alloc(vlan_id, *, status="ACTIVE", reservation_id=RES_ID):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(reservation_id),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=[SW],
            defined_switch_ids=[SW] if status == "ACTIVE" else [],
            created_switch_ids=[],
            status=status,
        )
        s.add(va)
        await s.commit()
        return va.id


async def _row(va_id, *, status="FAILED", intended="RELEASED", attempts=2, err=None, res=RES_ID):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(res),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(SW),
            port=PORT,
            status=status,
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _state(frozen):
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=frozen))
        await s.commit()


async def _get(row_id):
    async with TestSessionLocal() as s:
        return await s.get(L2PortAssignment, row_id)


async def _live_rows(res=RES_ID):
    """The port's live rows of `res`, keyed by allocation."""
    async with TestSessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == uuid.UUID(res),
                        L2PortAssignment.status != "RELEASED",
                    )
                )
            )
            .scalars()
            .all()
        )
    return {r.vlan_assignment_id: r for r in rows}


def _values(row):
    return (row.status, row.intended, row.vlan_assignment_id, row.attempts, row.last_error)


async def _owed(reason="plain_leave", *, n1_status="RELEASED", n1_vlan=OLD_VLAN):
    """A row owing the removal of PORT from N1 (attempts 2), and its values."""
    n1 = await _alloc(n1_vlan, status=n1_status)
    rid = await _row(n1, err=OWED_REASONS[reason])
    return n1, rid, _values(await _get(rid))


# --- the remove gate judges the row of the removal's allocation ---


@pytest.mark.parametrize("pending_join_older", [True, False])
async def test_the_remove_gate_judges_the_row_on_the_removal_s_allocation(pending_join_older):
    """The remove gate (`membership_needs_remove`) given N1 judges the port's row on N1
    (the owed removal: a removal belongs), whatever the key order says of the pending
    join on N2 beside it; given N2 it judges the pending join (nothing to remove), and
    given an allocation the port has no row on it judges the key's first row."""
    from datetime import datetime, timedelta, timezone

    from app.services.l2_membership_service import membership_needs_remove

    n1, rid, _ = await _owed()
    n2 = await _alloc(PREFERRED_VLAN)
    join = await _row(n2, intended="ACTIVE", err="boom")
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with TestSessionLocal() as s:
        older, newer = (join, rid) if pending_join_older else (rid, join)
        (await s.get(L2PortAssignment, older)).created_at = base
        (await s.get(L2PortAssignment, newer)).created_at = base + timedelta(seconds=1)
        await s.commit()
    async with TestSessionLocal() as s:
        assert await membership_needs_remove(s, RES_ID, SW, PORT, n1) is True
        assert await membership_needs_remove(s, RES_ID, SW, PORT, n2) is False
        first_is_owed = not pending_join_older
        assert await membership_needs_remove(s, RES_ID, SW, PORT, uuid.uuid4()) is first_is_owed


# --- issue #2125: each retry op names its own row ---


async def _two_due_rows(kind):
    """Two due rows of one port on two allocations: `removal_and_build` is the #2132
    layout (a removal owed on N1, a pending join on N2); `two_builds` is the race of
    the issue (two pending joins)."""
    n1 = await _alloc(OLD_VLAN)
    n2 = await _alloc(PREFERRED_VLAN)
    first_intended = "RELEASED" if kind == "removal_and_build" else "ACTIVE"
    x = await _row(n1, intended=first_intended, attempts=1, err="x-failed")
    y = await _row(n2, intended="ACTIVE", attempts=1, err="y-failed")
    return x, y


async def _rows_in_order(ids):
    async with TestSessionLocal() as s:
        loaded = {
            r.id: r
            for r in (
                await s.execute(select(L2PortAssignment).where(L2PortAssignment.id.in_(ids)))
            ).scalars()
        }
    return [loaded[i] for i in ids]


@pytest.mark.parametrize("order", ["x_first", "y_first"])
@pytest.mark.parametrize("failing", [OLD_VLAN, PREFERRED_VLAN], ids=["n1_op_fails", "n2_op_fails"])
async def test_a_retry_failure_lands_on_the_row_of_its_own_allocation(failing, order):
    """A removal owed on N1 and a pending join on N2, both due in one pass, in either
    load order: the op that fails records its failure (attempts, reason, direction) on
    the row of its own allocation, and the other op's success settles its own row."""
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    x, y = await _two_due_rows("removal_and_build")
    rows = await _rows_in_order([x, y] if order == "x_first" else [y, x])
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == failing)
    with _patches(execute_fn) as up:
        outcomes = await _reattempt_l2_rows(
            rows, _db_session_factory(), WiringRowClaims(), ctx=up.reader.fresh()
        )
    rx, ry = await _get(x), await _get(y)
    by_id = {o["id"]: o["outcome"] for o in outcomes}
    if failing == OLD_VLAN:
        assert _values(rx)[:4] == ("FAILED", "RELEASED", rx.vlan_assignment_id, 4)
        assert rx.last_error == "boom"
        assert (ry.status, ry.intended, ry.attempts) == ("ACTIVE", "ACTIVE", 1)
        assert by_id == {str(x): "still_failed", str(y): "reconnected"}
    else:
        assert rx.status == "RELEASED"
        assert (ry.status, ry.intended, ry.attempts, ry.last_error) == (
            "FAILED",
            "ACTIVE",
            4,
            "boom",
        )
        assert by_id == {str(x): "released", str(y): "still_failed"}


@pytest.mark.parametrize("order", ["x_first", "y_first"])
async def test_a_retry_failure_of_one_of_two_joins_lands_on_its_own_row(order):
    """The issue's staged sequence: two pending joins of one port on two allocations,
    the add on N2 failing. Its failure is written on the N2 row and never on the N1
    row. Loaded N2 first, the failing add runs first and records on its own row; loaded
    N1 first, the N1 add lands first and the N2 add is then skipped (the port is
    joined, `is_membership_active`), so the N2 row is left as it was."""
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    x, y = await _two_due_rows("two_builds")
    rows = await _rows_in_order([x, y] if order == "x_first" else [y, x])
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == PREFERRED_VLAN)
    with _patches(execute_fn) as up:
        await _reattempt_l2_rows(
            rows, _db_session_factory(), WiringRowClaims(), ctx=up.reader.fresh()
        )
    rx, ry = await _get(x), await _get(y)
    assert (rx.status, rx.attempts, rx.last_error) == ("ACTIVE", 1, None)
    if order == "y_first":
        assert (ry.status, ry.intended, ry.attempts, ry.last_error) == (
            "FAILED",
            "ACTIVE",
            4,
            "boom",
        )
    else:
        assert (ry.status, ry.attempts, ry.last_error) == ("FAILED", 1, "y-failed")


@pytest.mark.parametrize("order", ["x_first", "y_first"])
async def test_the_manual_retry_route_reports_each_row_of_one_port(order, monkeypatch):
    """Through the manual retry route (WIRE-RETRY-1): with the removal on N1 failing
    and the join on N2 landing, the response names the N1 row still_failed and the N2
    row reconnected, each with its own allocation."""
    import functools
    from datetime import datetime, timedelta, timezone

    from app.main import app
    from app.routers import executions as ex_router
    from app.services.wiring_retry_service import reattempt_reservation
    from httpx import ASGITransport, AsyncClient

    x, y = await _two_due_rows("removal_and_build")
    # The manual retry loads the reservation's FAILED rows oldest first.
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first, second = (x, y) if order == "x_first" else (y, x)
    async with TestSessionLocal() as s:
        (await s.get(L2PortAssignment, first)).created_at = base
        (await s.get(L2PortAssignment, second)).created_at = base + timedelta(seconds=1)
        await s.commit()
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == OLD_VLAN)
    with _patches(execute_fn) as up:
        monkeypatch.setattr(ex_router, "make_session_ctx_factory", _db_session_factory)
        monkeypatch.setattr(
            ex_router,
            "reattempt_reservation",
            functools.partial(reattempt_reservation, reader=up.reader),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.post(
                f"/internal/reservations/{RES_ID}/wiring/retry",
                headers={"X-Internal-Token": "test-token"},
            )
    assert resp.status_code == 200
    by_id = {r["id"]: r for r in resp.json()["results"]}
    rx, ry = await _get(x), await _get(y)
    assert by_id[str(x)]["outcome"] == "still_failed"
    assert by_id[str(x)]["vlan_assignment_id"] == str(rx.vlan_assignment_id)
    assert by_id[str(x)]["attempts"] == 4
    assert by_id[str(y)]["outcome"] == "reconnected"
    assert by_id[str(y)]["vlan_assignment_id"] == str(ry.vlan_assignment_id)
    assert (rx.intended, ry.status) == ("RELEASED", "ACTIVE")
