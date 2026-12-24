"""Postgres-live proof that each live reservation's wiring is applied once after an upgrade
(WIRE-LEDGER-22, WIRE-LAG-5).

The migration makes the version of every live reservation due, and the wiring lag sweep
applies it. Here the real migration runs in a scratch schema and the real sweep after it,
against a simulated Layer 1 switch that keeps its connections (a port is in one at a time,
and a disconnect that names a port frees it):

- on every case of tests/_wiring_applied_once.py the ledger step answers as on SQLite, the
  sweep asks the switch for exactly the case's calls, and the switch, the ledger, and the
  forks then hold the same pairs; the next sweep finds nothing due;
- a reservation whose wiring is as its fork asks on all three layers gets no driver call;
- while cabling does not answer a fork read (or answers another service's 404) nothing is
  driven and nothing is stamped; the first answer is applied;
- the sweep keeps its pace over many reservations: five a tick, the oldest saved first,
  each once;
- a frozen reservation's rows and version stay;
- the connects a real pass records are the ones the ledger step reads;
- the ledger and the wiring state take no write while the migration's transaction is open,
  and are read; a writer that already holds a row of either, also as a record of a build
  holds the wiring state (WIRE-LEDGER-4), is waited for, and the ledger row stays as it
  wrote it.

Used ledger (issue #819, docs/specs/TESTING.md): every test runs in a scratch schema of
its own (`scratch_schema`), whose tables are built from the models and which also holds a
frozen reservation's rows. The suite writes nothing to a service's schema.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services.nats_consumer import handle_wiring_changed
from app.services.wiring.upstream import ForkIntent
from app.services.wiring_lag_sweep import LagSweepMemory, run_wiring_lag_sweep
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _wiring_applied_once as once
from tests._upstream_stub import StubUpstreamReader, always

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _engine(schema: str, lock_timeout: str = "5s", name: str = ""):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": lock_timeout,
                "application_name": name,
            }
        },
    )


class _Lab:
    """A schema's reservations and forks, its switches, and the sweep over them."""

    def __init__(self, engine, name: str):
        self.engine, self.name = engine, name
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.types: dict[str, str] = {}
        self.joined: dict[str, set[frozenset]] = {}
        self.calls: list[tuple] = []
        # Reservation id: (the listed version, the listed time, its wires).
        self.forks: dict[str, tuple[int, object, list]] = {}
        self.memory = LagSweepMemory()

    async def add(self, *objects) -> None:
        async with self.sessions() as db:
            db.add_all(objects)
            await db.commit()

    async def upgrade(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(once.upgrade)

    def switch(self, switch_id, layer: int = 1, joined=()) -> str:
        self.types[str(switch_id)] = f"Layer {layer} Switch"
        self.joined[str(switch_id)] = {frozenset(pair) for pair in joined}
        return str(switch_id)

    def fork(self, res, wires, version: int = once.VERSION, minute: int = 0) -> None:
        self.forks[str(res)] = (version, once.at(minute), wires)

    @staticmethod
    def line(switch, *ports, layer="L1") -> list[dict]:
        """A line's cables: one from a device to each of the switch's ports."""
        return [
            {
                "device_a_id": str(uuid.uuid4()),
                "port_a": "e0",
                "device_b_id": str(switch),
                "port_b": port,
                "layer": layer,
                "edge_key": "-".join(ports),
            }
            for port in ports
        ]

    async def _device(self, device_id):
        if device_id not in self.types:
            return {"id": device_id, "name": "dut", "connection_type": "Server", "field_data": {}}
        return {
            "id": device_id,
            "name": "switch",
            "template_id": "t",
            "driver_id": str(uuid.uuid5(uuid.NAMESPACE_OID, device_id)),
            "driver_sha256": "sha",
            "driver_filename": "d.zip",
            "connection_type": self.types[device_id],
            "field_data": {},
        }

    def _drive(self, _path, action, context, method_kwargs=None, **_kwargs):
        if action not in ("login", "logout"):
            self.calls.append((action, *(str(v) for v in (method_kwargs or {}).values())))
        if action in ("connect_ports", "disconnect_ports"):
            switch = context["HERD_device_id"]
            pair = frozenset((method_kwargs["port_a"], method_kwargs["port_b"]))
            kept = {other for other in self.joined[switch] if not other & pair}
            self.joined[switch] = kept | ({pair} if action == "connect_ports" else set())
        return {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}

    def reader(self, fork_intents=None) -> StubUpstreamReader:
        return StubUpstreamReader(
            devices=self._device,
            templates=always({"id": "t", "name": "t", "sections": []}),
            latest_configs=always({"id": "v1", "config": {}}),
            protected_ports=always(frozenset()),
            fork_intents=fork_intents or (lambda res: self.forks[str(res)][2]),
        )

    def seams(self) -> ExitStack:
        stack = ExitStack()
        for target, answer in (
            ("app.services.driver_loader.load_driver", {"new": AsyncMock(return_value="/tmp/d")}),
            ("app.services.driver_loader.get_driver_metadata", {"new": AsyncMock(return_value={})}),
            ("app.services.driver_sandbox.execute_driver_method", {"side_effect": self._drive}),
            (
                "app.services.vlan_service.fetch_fabric_id",
                {"new": AsyncMock(return_value=uuid.UUID(int=7))},
            ),
        ):
            stack.enter_context(patch(target, **answer))
        return stack

    def _upstream(self, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(f"{settings.cabling_service_url}/internal/forks"):
            entries = [
                {
                    "reservation_id": res,
                    "latest_fork_version": version,
                    "latest_saved_at": saved.isoformat(),
                }
                for res, (version, saved, _wires) in self.forks.items()
            ]
            return httpx.Response(200, json={"forks": entries, "total": len(entries)})
        return httpx.Response(200, json={"status": "ACTIVE"})

    async def sweep(self, fork_intents=None) -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self._upstream)) as client:
            with self.seams():
                return await run_wiring_lag_sweep(
                    lambda: self.sessions(),
                    client=client,
                    reader=self.reader(fork_intents),
                    memory=self.memory,
                )

    async def version(self, res) -> int | None:
        async with self.sessions() as db:
            state = await db.get(ReservationWiringState, uuid.UUID(str(res)))
        return state.last_applied_fork_version

    async def active(self, switch) -> set[frozenset]:
        async with self.sessions() as db:
            rows = await db.scalars(
                select(L1ConnectionAssignment).where(
                    L1ConnectionAssignment.switch_device_id == uuid.UUID(str(switch)),
                    L1ConnectionAssignment.status == "ACTIVE",
                )
            )
            return {frozenset((r.port_a, r.port_b)) for r in rows}

    async def text_of(self, reservations) -> list[str]:
        """Every column of the reservations' ledger, run, and state rows, as text."""
        found = []
        async with self.engine.connect() as conn:
            for table in (
                "l1_connection_assignments",
                "execution_runs",
                "reservation_wiring_state",
            ):
                rows = await conn.execute(
                    text(
                        f"SELECT t::text FROM {table} t WHERE reservation_id = ANY(:ids) ORDER BY 1"
                    ),
                    {"ids": [uuid.UUID(str(r)) for r in reservations]},
                )
                found += [row[0] for row in rows]
        return found


@pytest.fixture
async def lab():
    async with scratch_schema(PG_DSN, Base.metadata, "wiring_once") as name:
        engine = _engine(name)
        try:
            await assert_connected_schema(engine, name)
            lab = _Lab(engine, name)
            # An ended reservation's rows, on a switch of its own.
            ended = once.Lab(once.CASES["a_later_connect_of_the_same_reservation"], frozen=True)
            await lab.add(*ended.objects())
            left = await lab.text_of(ended.res.values())
            assert len(left) == 6
            yield lab
            assert await lab.text_of(ended.res.values()) == left
        finally:
            await engine.dispose()


@pytest.mark.parametrize("name", once.CASES)
async def test_the_apply_after_the_upgrade_follows_the_forks(lab, name):
    case = once.CASES[name]
    seeded = once.Lab(case)
    await lab.add(*seeded.objects())
    switch = lab.switch(seeded.switch, joined=case.joined)
    for who, pairs in case.forks.items():
        lab.fork(seeded.res[who], [w for pair in pairs for w in lab.line(switch, *pair)])

    await lab.upgrade()
    assert lab.calls == []
    async with lab.sessions() as db:
        rows = [await db.get(L1ConnectionAssignment, row_id) for row_id in seeded.row_ids]
    assert [
        (row.status, round((row.created_at - once.T0).total_seconds() / 60)) for row in rows
    ] == case.after

    stats = await lab.sweep()
    assert stats["reconciled"] == stats["lagging"] == len(case.forks)
    assert len(lab.calls) == len(case.calls)
    assert {(call[0], *sorted(call[1:])) for call in lab.calls} == case.calls
    for who in case.forks:
        assert await lab.version(seeded.res[who]) == once.VERSION
    wanted = {frozenset(pair) for pairs in case.forks.values() for pair in pairs}
    # A pair at the retry cap waits for a manual retry, on either side.
    waiting = {frozenset(row.pair) for row in case.rows if row.status == "FAILED"}
    assert lab.joined[switch] - waiting == wanted - waiting
    assert await lab.active(switch) == wanted - waiting

    lab.calls.clear()
    assert (await lab.sweep())["lagging"] == 0
    assert lab.calls == []


async def test_wiring_that_is_as_the_fork_asks_gets_no_driver_call(lab):
    """A real pass wires a pair, a VLAN membership, and a route; the one after the upgrade
    asks no switch for anything."""
    res = uuid.uuid4()
    one, two, three = (lab.switch(uuid.uuid4(), layer) for layer in (1, 2, 3))
    route = {"device_id": three, "destination": "10.9.0.0/24", "next_hop": "10.9.0.1"}
    route |= {"interface": "e9", "virtual_router": None, "validated_config_version_id": "v1"}
    intent = ForkIntent(
        [*lab.line(one, *once.P12), *lab.line(two, "q1"), *lab.line(three, "e9")],
        {three: [route]},
    )
    lab.fork(res, intent, version=1)
    with lab.seams():
        await handle_wiring_changed(
            {"reservation_id": str(res), "fork_version": 1},
            lambda: lab.sessions(),
            reader=lab.reader(),
        )
    assert {call[0] for call in lab.calls} >= {"connect_ports", "add_to_vlan", "configure_route"}
    rows = {}
    for step in ("before", "after"):
        async with lab.sessions() as db:
            rows[step] = [
                (row.id, row.status, row.attempts)
                for model in (L1ConnectionAssignment, L2PortAssignment, RouteAssignment)
                for row in await db.scalars(select(model).where(model.reservation_id == res))
            ]
        if step == "before":
            lab.calls.clear()
            await lab.upgrade()
            assert await lab.version(res) == 0
            assert (await lab.sweep())["reconciled"] == 1
    assert lab.calls == []
    assert [status for _id, status, _attempts in rows["before"]] == ["ACTIVE"] * 3
    assert rows["after"] == rows["before"]
    assert await lab.version(res) == 1


@pytest.mark.parametrize("answer", [(503, {}), (404, {"json": {"detail": "Not Found"}})])
async def test_a_fork_read_with_no_answer_defers_the_apply(lab, answer):
    case = once.CASES["the_fork_holds_another_pair"]
    seeded = once.Lab(case)
    await lab.add(*seeded.objects())
    switch = lab.switch(seeded.switch, joined=case.joined)
    lab.fork(seeded.res["A"], lab.line(switch, *once.P13))
    await lab.upgrade()
    ledger = await lab.text_of(seeded.res.values())

    status, body = answer
    transport = httpx.MockTransport(lambda _request: httpx.Response(status, **body))
    async with httpx.AsyncClient(transport=transport) as cabling:
        unanswered = StubUpstreamReader(client=cabling)
        for _tick in range(2):
            stats = await lab.sweep(fork_intents=unanswered.read_fork_intent)
            assert (stats["attempted"], stats["upstream_failed"]) == (1, 1)
    assert lab.calls == []
    assert await lab.text_of(seeded.res.values()) == ledger

    assert (await lab.sweep())["reconciled"] == 1
    assert lab.joined[switch] == {frozenset(once.P13)}
    assert await lab.version(seeded.res["A"]) == once.VERSION


async def test_the_sweep_keeps_its_pace_over_many_reservations(lab):
    """Twelve reservations: five a tick, the oldest saved first, each applied once."""
    switch = lab.switch(uuid.uuid4())
    minutes = [7, 2, 11, 0, 5, 9, 1, 10, 4, 8, 3, 6]
    by_age = {}
    for minute in minutes:
        by_age[minute] = res = uuid.uuid4()
        await lab.add(
            ReservationWiringState(reservation_id=res, last_applied_fork_version=once.VERSION)
        )
        lab.fork(res, lab.line(switch, f"a{minute}", f"b{minute}"), minute=minute)
    await lab.upgrade()
    ticks = []
    while (await lab.sweep())["attempted"]:
        ticks.append([call[1] for call in lab.calls])
        lab.calls.clear()
    assert ticks == [[f"a{m}" for m in tick] for tick in (range(5), range(5, 10), (10, 11))]
    assert {await lab.version(res) for res in by_age.values()} == {once.VERSION}


async def test_the_migration_reads_the_connects_a_pass_records(lab):
    """A real pass connects p1 to p3; the ledger step orders another row on p1 by its run."""
    res, switch = uuid.uuid4(), lab.switch(uuid.uuid4())
    lab.fork(res, lab.line(switch, *once.P13), version=1)
    with lab.seams():
        await handle_wiring_changed(
            {"reservation_id": str(res), "fork_version": 1},
            lambda: lab.sessions(),
            reader=lab.reader(),
        )
    other = L1ConnectionAssignment(
        reservation_id=res,
        switch_device_id=uuid.UUID(switch),
        port_a="p1",
        port_b="p2",
        created_at=once.T0,
    )
    await lab.add(other)
    assert await lab.active(switch) == {frozenset(once.P12), frozenset(once.P13)}
    await lab.upgrade()
    assert await lab.active(switch) == {frozenset(once.P13)}


@pytest.mark.parametrize(
    "hold",
    [
        "SELECT id FROM l1_connection_assignments WHERE id = :id FOR UPDATE",
        "SELECT frozen FROM reservation_wiring_state WHERE reservation_id = "
        "(SELECT reservation_id FROM l1_connection_assignments WHERE id = :id) FOR SHARE",
        "UPDATE reservation_wiring_state SET frozen = true WHERE reservation_id = "
        "(SELECT reservation_id FROM l1_connection_assignments WHERE id = :id)",
    ],
    ids=["ledger_row", "record_of_a_build", "wiring_state"],
)
async def test_the_upgrade_waits_for_a_writer_that_holds_a_row(lab, hold):
    """The writer holds a row of one of the two tables, the upgrade starts and waits, the
    writer writes the ledger row and commits. The ledger step then reads it as written."""
    seeded = once.Lab(once.CASES["a_later_connect_of_the_same_reservation"])
    await lab.add(*seeded.objects())
    row = {"id": seeded.row_ids[0]}
    name = f"{lab.name}_upgrade"
    upgrading = _engine(lab.name, lock_timeout="30s", name=name)

    async def upgrade():
        async with upgrading.begin() as conn:
            await conn.run_sync(once.upgrade)

    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE application_name = :name AND wait_event_type = 'Lock'"
    )
    task = None
    try:
        async with lab.engine.connect() as writer:
            await writer.execute(text(hold), row)
            task = asyncio.create_task(upgrade())
            async with lab.engine.connect() as watcher:
                async with asyncio.timeout(20):
                    while not await watcher.scalar(waiting, {"name": name}):
                        await watcher.rollback()
                        await asyncio.sleep(0.02)
            await writer.execute(
                text(
                    "UPDATE l1_connection_assignments SET status = 'RELEASED', "
                    "intended = 'RELEASED', last_error = 'by the writer' WHERE id = :id"
                ),
                row,
            )
            await writer.commit()
        await asyncio.wait_for(task, 30)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await upgrading.dispose()
    async with lab.sessions() as db:
        kept = await db.get(L1ConnectionAssignment, seeded.row_ids[0])
    assert (kept.status, kept.last_error, kept.released_at) == ("RELEASED", "by the writer", None)


async def test_the_ledger_takes_no_write_while_the_upgrade_runs(lab):
    seeded = once.Lab(once.CASES["the_forks_pairs_are_the_ledgers"])
    await lab.add(*seeded.objects())
    other = _engine(lab.name, lock_timeout="100ms")
    writes = (
        text("UPDATE l1_connection_assignments SET attempts = attempts + 1"),
        text("UPDATE reservation_wiring_state SET frozen = true"),
        # The first lock of a record of a build (`hold_wiring_state`).
        text("SELECT frozen FROM reservation_wiring_state FOR SHARE"),
    )
    try:
        async with lab.engine.connect() as conn:
            await conn.run_sync(once.upgrade)
            async with other.connect() as reader:
                count = await reader.scalar(text("SELECT count(*) FROM l1_connection_assignments"))
                assert count == 4
            for write in writes:
                with pytest.raises(DBAPIError) as refused:
                    async with other.begin() as writer:
                        await writer.execute(write)
                assert "lock timeout" in str(refused.value.orig)
            await conn.rollback()
    finally:
        await other.dispose()
