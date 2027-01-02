"""Postgres-live proof that an owed L2 removal keeps its own row when its port joins
again (issues #2132 and #2125, WIRE-LEDGER-2, WIRE-LEDGER-3, WIRE-LEDGER-4,
WIRE-LEDGER-6, WIRE-L2-7).

Invariant: a row that owes the removal of its port from allocation N1 (FAILED, intended
RELEASED) keeps naming N1 until that removal succeeds or is settled, whatever another
writer records for the port on N2; and `uq_l2_live_per_res_switch_port_vlan` holds the
two rows side by side on PostgreSQL. Here, on a ledger that already holds another
reservation's FAILED row on the same switch and port and its ACTIVE row on the next
port, and this reservation's ACTIVE and RELEASED rows on another switch, all asserted
unchanged:

  - each writer that names N2 for a port holding the owed row on N1 (the FAILED flip of
    a join, the frozen park, a lost join's owed write, and a failure written by key)
    leaves the owed row as it was and writes a row of its own on N2;
  - a release-direction failure by key that names N1 (a lost join's owed write, a
    failed removal) for a port whose row is ACTIVE on N2 records its own row on N1 and
    leaves the ACTIVE row as it was; an ordinary failed leave writes its own row on N1;
  - the index takes the owed row and the new row side by side, and refuses a second
    live row on either allocation with SQLSTATE 23505;
  - the manual retry channel, driver stubbed, removes N1's number from the port and
    releases the owed row, and leaves the join's ACTIVE row on N2; with two due rows of
    one port on two allocations, a failing op's failure lands on its own row.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema
of its own, created and committed for the test and dropped after, whose tables are built
from the models; in the gate's `_gate-pg-live-tests` phase the suite writes nothing to
the gate's execution schema (its only statements there are the scratch schemas' CREATE
and DROP and the schema check). The retry is the manual channel, which selects only this
reservation's rows, so the seeded foreign FAILED rows are never driven.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_UNDO_PENDING_REMOVAL,
    record_l2_failed,
    record_l2_membership_active,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import no_retry_backoff
from tests._upstream_stub import StubUpstreamReader, always

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
PORT = "0/0/1"
N1_VLAN = 2101
N2_VLAN = 2102
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}
FAILURE = {"success": False, "output": None, "error": "boom", "duration_ms": 1}


def _engine(schema: str):
    return create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": schema, "lock_timeout": "5s"}}
    )


class _Ledger:
    """A scratch schema holding one reservation's port and the foreign rows around it."""

    def __init__(self, engine):
        self.engine = engine
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.res = uuid.uuid4()
        self.sw = uuid.uuid4()
        self.fabric = uuid.uuid4()

    def factory(self):
        sf = self.sf

        class _Ctx:
            async def __aenter__(self):
                self._s = sf()
                return self._s

            async def __aexit__(self, *args):
                await self._s.close()

        return lambda: _Ctx()

    async def alloc(self, vlan_id, *, status="ACTIVE", res=None):
        async with self.sf() as s:
            va = VlanAssignment(
                reservation_id=res or self.res,
                fabric_id=self.fabric,
                vlan_id=vlan_id,
                switch_device_ids=[str(self.sw)],
                defined_switch_ids=[str(self.sw)],
                created_switch_ids=[],
                status=status,
            )
            s.add(va)
            await s.commit()
            return va.id

    async def row(
        self, va, *, status="FAILED", intended="RELEASED", err="boom", res=None, sw=None, port=PORT
    ):
        async with self.sf() as s:
            row = L2PortAssignment(
                reservation_id=res or self.res,
                vlan_assignment_id=va,
                switch_device_id=sw or self.sw,
                port=port,
                status=status,
                intended=intended,
                attempts=2 if status == "FAILED" else 0,
                last_error=err if status == "FAILED" else None,
            )
            s.add(row)
            await s.commit()
            return row.id

    async def frozen(self):
        async with self.sf() as s:
            s.add(ReservationWiringState(reservation_id=self.res, frozen=True))
            await s.commit()

    async def seed_foreign(self) -> None:
        """Another reservation's FAILED row on this switch and port and its ACTIVE row on
        the next port (their own allocations, numbers of their own; an ACTIVE row of
        another reservation on this port would settle the owed removal with no driver
        call, WIRE-LEDGER-16), and this reservation's ACTIVE and
        RELEASED rows on another switch (none FAILED: the manual retry drives every
        FAILED row of the reservation); their values are snapshotted."""
        other = uuid.uuid4()
        other_va = await self.alloc(N2_VLAN + 50, res=other)
        await self.row(other_va, status="ACTIVE", intended="ACTIVE", res=other, port="0/0/2")
        other_va2 = await self.alloc(N2_VLAN + 51, res=other, status="RELEASED")
        await self.row(other_va2, res=other)
        own_va = await self.alloc(N2_VLAN + 52)
        await self.row(own_va, status="RELEASED", sw=uuid.uuid4())
        await self.row(own_va, status="ACTIVE", intended="ACTIVE", sw=uuid.uuid4())
        self.foreign_before = await self.foreign()

    async def foreign(self):
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(L2PortAssignment)
                    .where(
                        (L2PortAssignment.reservation_id != self.res)
                        | (L2PortAssignment.switch_device_id != self.sw)
                    )
                    .order_by(L2PortAssignment.id)
                )
            ).scalars()
            return [
                (r.id, r.reservation_id, r.vlan_assignment_id, r.status, r.intended, r.attempts)
                for r in rows
            ]

    async def get(self, row_id):
        async with self.sf() as s:
            return await s.get(L2PortAssignment, row_id)

    async def live(self) -> dict:
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == self.res,
                        L2PortAssignment.switch_device_id == self.sw,
                        L2PortAssignment.status != "RELEASED",
                    )
                )
            ).scalars()
            return {r.vlan_assignment_id: r for r in rows}


@pytest.fixture
async def ledger():
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"ledger_2132_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        led = _Ledger(engine)
        await led.seed_foreign()
        yield led
        assert await led.foreign() == led.foreign_before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


def _values(row):
    return (row.status, row.intended, row.vlan_assignment_id, row.attempts, row.last_error)


def _sqlstate(exc: IntegrityError) -> str | None:
    cause = exc.orig.__cause__ if exc.orig is not None else None
    return getattr(cause, "sqlstate", None) if isinstance(cause, asyncpg.PostgresError) else None


WRITERS = ["flip", "frozen_park", "owed_write", "failure_by_key"]


@pytest.mark.parametrize("writer", WRITERS)
async def test_each_writer_leaves_the_owed_row_on_its_allocation_and_writes_its_own(ledger, writer):
    n1 = await ledger.alloc(N1_VLAN, status="RELEASED")
    owed = await ledger.row(n1, err="remove_from_vlan failed: boom")
    before = _values(await ledger.get(owed))
    n2 = await ledger.alloc(N2_VLAN, status="RELEASED" if writer == "owed_write" else "ACTIVE")
    if writer == "frozen_park":
        await ledger.frozen()
    async with ledger.sf() as s:
        if writer == "failure_by_key":
            await record_l2_failed(
                s, ledger.res, n2, ledger.sw, PORT, 3, "driver login failed: x", intended="ACTIVE"
            )
        else:
            await record_l2_membership_active(
                s, ledger.res, n2, ledger.sw, PORT, undo_lost_join=AsyncMock(return_value=False)
            )
    assert _values(await ledger.get(owed)) == before
    rows = await ledger.live()
    assert set(rows) == {n1, n2}
    expected = {
        "flip": ("ACTIVE", "ACTIVE", None),
        "frozen_park": ("FAILED", "RELEASED", FROZEN_JOIN_PENDING_REMOVAL),
        "owed_write": ("FAILED", "RELEASED", JOIN_UNDO_PENDING_REMOVAL),
        "failure_by_key": ("FAILED", "ACTIVE", "driver login failed: x"),
    }[writer]
    assert (rows[n2].status, rows[n2].intended, rows[n2].last_error) == expected


@pytest.mark.parametrize("writer", ["owed_write", "leave_failure", "ordinary_leave"])
async def test_a_release_failure_by_key_leaves_an_active_row_of_another_allocation(ledger, writer):
    """The reverse order: the port's row is ACTIVE on N2 and a release-direction
    failure by key names N1 (a lost join's owed write, or a failed removal). The write
    records its own row on N1 and the ACTIVE row on N2 keeps its values. The ordinary
    failed leave, whose ACTIVE row is on N1 itself, is written on that row in place."""
    n2 = await ledger.alloc(N2_VLAN)
    active = await ledger.row(n2, status="ACTIVE", intended="ACTIVE")
    before = _values(await ledger.get(active))
    n1 = await ledger.alloc(N1_VLAN, status="RELEASED" if writer == "owed_write" else "ACTIVE")
    leave = None
    if writer == "ordinary_leave":
        leave = await ledger.row(n1, status="ACTIVE", intended="ACTIVE")
    async with ledger.sf() as s:
        if writer == "owed_write":
            written = await record_l2_membership_active(
                s, ledger.res, n1, ledger.sw, PORT, undo_lost_join=AsyncMock(return_value=False)
            )
        else:
            written = await record_l2_failed(
                s,
                ledger.res,
                n1,
                ledger.sw,
                PORT,
                3,
                "remove_from_vlan failed: x",
                intended="RELEASED",
            )
    assert _values(await ledger.get(active)) == before
    rows = await ledger.live()
    assert set(rows) == {n1, n2}
    assert written.id == rows[n1].id != active
    if leave is not None:
        assert written.id == leave
    reason = JOIN_UNDO_PENDING_REMOVAL if writer == "owed_write" else "remove_from_vlan failed: x"
    assert (rows[n1].status, rows[n1].intended, rows[n1].last_error) == (
        "FAILED",
        "RELEASED",
        reason,
    )


@pytest.mark.parametrize("second_on", ["n1", "n2"])
async def test_the_index_holds_the_two_rows_and_refuses_a_third(ledger, second_on):
    n1 = await ledger.alloc(N1_VLAN, status="RELEASED")
    n2 = await ledger.alloc(N2_VLAN)
    await ledger.row(n1)
    await ledger.row(n2, status="ACTIVE", intended="ACTIVE")
    with pytest.raises(IntegrityError) as refused:
        await ledger.row(n1 if second_on == "n1" else n2, intended="ACTIVE")
    assert _sqlstate(refused.value) == "23505"
    assert set(await ledger.live()) == {n1, n2}


def _driver(fail_vlan=None):
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("vlan_id")))
        membership = action in ("add_to_vlan", "remove_from_vlan")
        return FAILURE if membership and mk.get("vlan_id") == fail_vlan else SUCCESS

    return execute_fn, calls


def _stack(ledger, execute_fn):
    switch = {
        "id": str(ledger.sw),
        "name": "L2",
        "template_id": "tmpl-1",
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Layer 2 Switch",
        "field_data": {"ip": "10.0.0.1"},
    }
    dut = str(uuid.uuid4())

    async def _device(device_id, client=None):
        if str(device_id) == str(ledger.sw):
            return switch
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    wire = {
        "device_a_id": dut,
        "port_a": "eth0",
        "device_b_id": str(ledger.sw),
        "port_b": PORT,
        "layer": "L1",
        "physical_connection_id": None,
        "edge_key": None,
    }
    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
    )
    stack.enter_context(
        patch(
            "app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=ledger.fabric)
        )
    )
    stack.enter_context(no_retry_backoff())
    stack.reader = StubUpstreamReader(
        devices=_device,
        templates=always({"id": "tmpl-1", "sections": []}),
        fork_intents=always([wire]),
    )
    return stack


async def test_the_retry_finishes_the_owed_removal_beside_the_join(ledger):
    from app.services.wiring_retry_service import reattempt_reservation

    n1 = await ledger.alloc(N1_VLAN, status="RELEASED")
    owed = await ledger.row(n1)
    n2 = await ledger.alloc(N2_VLAN)
    joined = await ledger.row(n2, status="ACTIVE", intended="ACTIVE")
    execute_fn, calls = _driver()
    with _stack(ledger, execute_fn) as up:
        result = await reattempt_reservation(ledger.res, ledger.factory(), reader=up.reader)
    assert ("remove_from_vlan", N1_VLAN) in calls
    assert ("remove_from_vlan", N2_VLAN) not in calls
    assert (await ledger.get(owed)).status == "RELEASED"
    assert (await ledger.get(joined)).status == "ACTIVE"
    assert [(r["id"], r["outcome"]) for r in result["results"]] == [(str(owed), "released")]


@pytest.mark.parametrize("fail_vlan", [N1_VLAN, N2_VLAN])
async def test_a_retry_failure_of_one_ports_two_rows_lands_on_its_own_row(ledger, fail_vlan):
    from app.services.wiring_retry_service import reattempt_reservation

    n1 = await ledger.alloc(N1_VLAN)
    n2 = await ledger.alloc(N2_VLAN)
    removal = await ledger.row(n1)
    build = await ledger.row(n2, intended="ACTIVE")
    execute_fn, _calls = _driver(fail_vlan)
    with _stack(ledger, execute_fn) as up:
        await reattempt_reservation(ledger.res, ledger.factory(), reader=up.reader)
    r, b = await ledger.get(removal), await ledger.get(build)
    if fail_vlan == N1_VLAN:
        assert (r.status, r.intended, r.vlan_assignment_id, r.attempts) == (
            "FAILED",
            "RELEASED",
            n1,
            5,
        )
        assert (b.status, b.attempts) == ("ACTIVE", 2)
    else:
        assert r.status == "RELEASED"
        assert (b.status, b.intended, b.vlan_assignment_id, b.attempts) == (
            "FAILED",
            "ACTIVE",
            n2,
            5,
        )
