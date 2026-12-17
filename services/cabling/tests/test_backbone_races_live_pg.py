"""Postgres-live races of ADR 0019 phase 1: BB-PATH-5 and BB-PATH-6.

SQLite never blocks one session on another, so only a real Postgres can show that the
advisory keys serialize the writers these rules name:

- BB-PATH-5, two forks and the last free channel: two saves of two forks choose the
  same free trunk at the same time. One wins; the loser's claim check meets a port path
  choice did not see held, so it starts again from path choice. With a third trunk free
  it takes that one; with none left it is refused with 409.
- BB-PATH-6, a save against a sharing change: a save that adds a link over a shared
  trunk and an admin change of that trunk to exclusive run at the same time, while
  another active fork already uses the trunk. Both take the trunk's `forkport` keys
  before they count, so they cannot both pass: the trunk never ends exclusive under two
  active forks.
- BB-SHARE-2, a sharing change against a delete or a create in its chain: both take the
  one sharing-writes key before they read again what they decided on, so they cannot
  both pass, and no chain ends half shared.
- TOPO-SHARE-6, a sharing change against the delete of a lone trunk: the change reads
  its start cable again under the keys, so a delete that committed between its first
  walk and its keys is a 409, in both directions. This test orders the two writers with
  events (the change waits before its keys until the delete has committed), not with
  the barrier below.

An ``asyncio.Barrier`` holds each writer right after its check (the claim check, the
count of forks, the chain read again, or a create's or delete's check) until the other
writer has passed its own check too, or half a second has passed. With the keys, the
second writer is still waiting for them, so the first commits alone; without them, both
checks read the state before either commit.

Environment: `HERD_TEST_PG_DSN` names the database (unset or empty, the suite is
skipped and connects to nothing; a named database that does not answer skips it too),
and `HERD_TEST_PG_REQUIRED` turns either skip into an error (herd_common.pg_live_suite).
Every row a test writes carries fresh random ids and is deleted in a finally; fork
versions and fork connections cascade with their fork.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.config import settings
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkStatus_ACTIVE, ForkVersion, ReservationFork
from app.routes.forks import save_fork_internal
from app.schemas.connection import ConnectionCreate
from app.schemas.fork import ForkSaveRequest
from app.services import connection_service, fork_save_service, link_sharing
from fastapi import HTTPException
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


# The mapped tables carry schema=None in this suite (services/cabling/conftest.py sets
# DB_SCHEMA=""); every connection sets its search_path to the migrated schema instead of
# reassigning a table's schema (issue #1743).
CABLING_SCHEMA = "cabling"
_CONNECT_ARGS = {"server_settings": {"search_path": CABLING_SCHEMA}}
TOKEN = "live-race-token"


@pytest.fixture
async def session_factory(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, CABLING_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Cleanup:
    def __init__(self, session_factory) -> None:
        self.session_factory = session_factory
        self.connections: list[uuid.UUID] = []
        self.forks: list[uuid.UUID] = []

    async def cable(self, da, pa, db_dev, pb, sharing="exclusive") -> uuid.UUID:
        async with self.session_factory() as db:
            conn = Connection(
                device_a_id=da,
                port_a=pa,
                device_b_id=db_dev,
                port_b=pb,
                created_by="live-race-test",
                sharing=sharing,
            )
            db.add(conn)
            await db.commit()
        self.connections.append(conn.id)
        return conn.id

    async def fork(self, *wires) -> tuple[uuid.UUID, uuid.UUID]:
        rid = uuid.uuid4()
        async with self.session_factory() as db:
            fork = ReservationFork(reservation_id=rid, status=ForkStatus_ACTIVE)
            db.add(fork)
            await db.flush()
            db.add(ForkVersion(fork_id=fork.id, version_number=1))
            for da, pa, db_dev, pb in wires:
                db.add(
                    ForkConnection(
                        fork_id=fork.id,
                        device_a_id=da,
                        port_a=pa,
                        device_b_id=db_dev,
                        port_b=pb,
                        layer="L1",
                        created_by="live-race-test",
                    )
                )
            await db.commit()
        self.forks.append(fork.id)
        return rid, fork.id

    async def drop(self) -> None:
        async with self.session_factory() as db:
            if self.forks:
                await db.execute(delete(ReservationFork).where(ReservationFork.id.in_(self.forks)))
            if self.connections:
                await db.execute(delete(Connection).where(Connection.id.in_(self.connections)))
            await db.commit()


def _canvas(a: uuid.UUID, b: uuid.UUID) -> dict:
    return {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
        ],
        "edges": [{"id": "e0", "source": "n0", "target": "n1"}],
    }


async def _save(session_factory, rid: uuid.UUID, a: uuid.UUID, b: uuid.UUID):
    async with session_factory() as db:
        return await save_fork_internal(
            reservation_id=rid,
            body=ForkSaveRequest(canvas_data=_canvas(a, b), member_device_ids=[a, b]),
            x_internal_token=TOKEN,
            db=db,
        )


def _barrier_after(module, name: str, barrier: asyncio.Barrier, monkeypatch) -> None:
    """Run the real check, then hold the writer until the other writer has passed its
    own check too (or 0.5 s), once per task. With the keys in place the other writer
    is still waiting for them, so the wait times out and this one commits first;
    without them both checks run on the state before either commit, which is the
    race."""
    real = getattr(module, name)
    passed: set[int] = set()

    async def wrapped(*args, **kwargs):
        result = await real(*args, **kwargs)
        task = id(asyncio.current_task())
        if task not in passed:
            passed.add(task)
            try:
                await asyncio.wait_for(barrier.wait(), timeout=0.5)
            except TimeoutError:
                pass
        return result

    monkeypatch.setattr(module, name, wrapped)


async def _trunk_rows(session_factory, s1, s2) -> list[tuple]:
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(ForkConnection.fork_id, ForkConnection.port_a, ForkConnection.port_b).where(
                    ForkConnection.device_a_id.in_([s1, s2]),
                    ForkConnection.device_b_id.in_([s1, s2]),
                )
            )
        ).all()
    return [tuple(r) for r in rows]


@pytest.mark.parametrize("free_trunks", [1, 2])
async def test_two_forks_and_the_last_free_channel(session_factory, monkeypatch, free_trunks):
    """t1 is held by a third fork. With one free trunk (t2) one save wins it and the
    other is refused with 409; with two (t2, t3) the loser starts again from path
    choice and takes t3. Either way no trunk port is wired by two forks."""
    rows = Cleanup(session_factory)
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    d1, d2, d3, d4 = (uuid.uuid4() for _ in range(4))
    try:
        await rows.cable(s1, "t1", s2, "t1")
        for index in range(2, 2 + free_trunks):
            await rows.cable(s1, f"t{index}", s2, f"t{index}")
        await rows.cable(d1, "e0", s1, "p1")
        await rows.cable(s2, "p1", d2, "e0")
        await rows.cable(d3, "e0", s1, "p3")
        await rows.cable(s2, "p3", d4, "e0")
        await rows.fork((s1, "t1", s2, "t1"))
        rid_a, _ = await rows.fork()
        rid_b, _ = await rows.fork()

        _barrier_after(fork_save_service, "assert_no_port_claims", asyncio.Barrier(2), monkeypatch)
        results = await asyncio.gather(
            _save(session_factory, rid_a, d1, d2),
            _save(session_factory, rid_b, d3, d4),
            return_exceptions=True,
        )
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert [r for r in results if isinstance(r, BaseException) and r not in refused] == []
        if free_trunks == 1:
            assert len(refused) == 1, results
            assert refused[0].status_code == 409
            assert refused[0].detail["message"] == (
                "One or more ports are already claimed by another active reservation"
            )
        else:
            assert refused == [], results

        trunk_rows = await _trunk_rows(session_factory, s1, s2)
        ports = [port for _fork, port, _b in trunk_rows]
        assert sorted(ports) == sorted(set(ports)), trunk_rows
        assert len(trunk_rows) == 1 + (2 if free_trunks == 2 else 1)
    finally:
        await rows.drop()


async def test_a_save_and_a_change_to_exclusive_cannot_both_pass(session_factory, monkeypatch):
    """Fork A already wires the shared trunk. Fork B's save over it and the admin's
    change of it to exclusive race; at most one passes, and the trunk never ends
    exclusive while two active forks wire it."""
    rows = Cleanup(session_factory)
    s1, s2, d3, d4 = (uuid.uuid4() for _ in range(4))
    try:
        trunk = await rows.cable(s1, "t1", s2, "t1", sharing="shared")
        await rows.cable(d3, "e0", s1, "p3")
        await rows.cable(s2, "p3", d4, "e0")
        await rows.fork((s1, "t1", s2, "t1"))
        rid_b, fork_b = await rows.fork()

        async def _layer2(device_ids):
            return {d: "Layer 2 Switch" for d in device_ids}

        monkeypatch.setattr(link_sharing, "fetch_device_types", _layer2)
        barrier = asyncio.Barrier(2)
        _barrier_after(fork_save_service, "assert_no_port_claims", barrier, monkeypatch)
        _barrier_after(link_sharing, "reservations_using", barrier, monkeypatch)

        async def _make_exclusive():
            async with session_factory() as db:
                conn = await db.get(Connection, trunk)
                return await link_sharing.apply_sharing(db, conn, "exclusive", "admin")

        results = await asyncio.gather(
            _save(session_factory, rid_b, d3, d4), _make_exclusive(), return_exceptions=True
        )
        save_result, change_result = results
        for result in results:
            if isinstance(result, BaseException):
                assert isinstance(result, HTTPException) and result.status_code == 409, results
        assert sum(not isinstance(r, BaseException) for r in results) == 1, results

        async with session_factory() as db:
            sharing = (await db.get(Connection, trunk)).sharing
        b_on_trunk = [r for r in await _trunk_rows(session_factory, s1, s2) if r[0] == fork_b]
        if sharing == "exclusive":
            assert b_on_trunk == []
            assert isinstance(save_result, HTTPException)
        else:
            assert len(b_on_trunk) == 1
            assert change_result.detail["error"] == "shared_link_in_use"
    finally:
        await rows.drop()


def _panel_lab(rows: Cleanup, types: dict, monkeypatch):
    """Inventory and execution stood in for: s1 and s2 are Layer 2 switches, the panel
    has no driver, the server is a server, and no port has a wiring row."""

    async def _types(device_ids):
        return {d: types[d] for d in device_ids if d in types}

    async def _no_rows(ports):
        return []

    monkeypatch.setattr(link_sharing, "fetch_device_types", _types)
    monkeypatch.setattr(link_sharing, "fetch_unreleased_ports", _no_rows)


async def _sharing_of(session_factory, ids) -> dict:
    async with session_factory() as db:
        query = select(Connection.id, Connection.sharing).where(Connection.id.in_(ids))
        rows = (await db.execute(query)).all()
    return dict(rows)


async def test_a_change_to_shared_and_a_delete_in_its_chain_cannot_both_pass(
    session_factory, monkeypatch
):
    """Review O3: s1 - panel - s2 is made shared while the panel-s2 cable is deleted.
    Both take the sharing-writes key before they read again what they decided on, so
    exactly one passes, and no chain ends with one cable shared and the other gone."""
    rows = Cleanup(session_factory)
    s1, panel, s2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        first = await rows.cable(s1, "up", panel, "f1")
        second = await rows.cable(panel, "r1", s2, "up")
        _panel_lab(rows, {s1: "Layer 2 Switch", s2: "Layer 2 Switch", panel: None}, monkeypatch)
        barrier = asyncio.Barrier(2)
        _barrier_after(link_sharing, "walk_chain_cached", barrier, monkeypatch)
        _barrier_after(connection_service, "check_delete", barrier, monkeypatch)

        async def _share():
            async with session_factory() as db:
                conn = await db.get(Connection, first)
                return await link_sharing.apply_sharing(
                    db, conn, "shared", "admin", expected=[first, second]
                )

        async def _delete():
            async with session_factory() as db:
                return await connection_service.delete_connection(db, second)

        results = await asyncio.gather(_share(), _delete(), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                assert isinstance(result, HTTPException) and result.status_code == 409, results
                assert result.detail["error"] == "sharing_chain_changed", results
        assert sum(not isinstance(r, BaseException) for r in results) == 1, results
        state = await _sharing_of(session_factory, [first, second])
        assert state in (
            {first: "shared", second: "shared"},
            {first: "exclusive"},
        ), state
    finally:
        await rows.drop()


async def test_a_change_to_shared_and_a_new_cable_at_its_panel_cannot_both_pass(
    session_factory, monkeypatch
):
    """s1 - panel - s2 is made shared while a server is cabled to the panel. Exactly
    one passes: the chain never ends shared with an exclusive server cable in it."""
    rows = Cleanup(session_factory)
    s1, panel, s2, server = (uuid.uuid4() for _ in range(4))
    try:
        first = await rows.cable(s1, "up", panel, "f1")
        second = await rows.cable(panel, "r1", s2, "up")
        _panel_lab(
            rows,
            {s1: "Layer 2 Switch", s2: "Layer 2 Switch", panel: None, server: "Server"},
            monkeypatch,
        )
        barrier = asyncio.Barrier(2)
        _barrier_after(link_sharing, "walk_chain_cached", barrier, monkeypatch)
        _barrier_after(connection_service, "check_new_exclusive_cables", barrier, monkeypatch)
        monkeypatch.setattr(settings, "enforce_device_group_boundaries", False)

        async def _share():
            async with session_factory() as db:
                conn = await db.get(Connection, first)
                return await link_sharing.apply_sharing(
                    db, conn, "shared", "admin", expected=[first, second]
                )

        async def _create():
            async with session_factory() as db:
                conn = await connection_service.create_connection(
                    db,
                    ConnectionCreate(
                        device_a_id=panel, port_a="f2", device_b_id=server, port_b="eth0"
                    ),
                    "admin",
                )
                rows.connections.append(conn.id)
                return conn

        results = await asyncio.gather(_share(), _create(), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                assert isinstance(result, HTTPException) and result.status_code == 409, results
                assert result.detail["error"] == "sharing_chain_changed", results
        assert sum(not isinstance(r, BaseException) for r in results) == 1, results
        async with session_factory() as db:
            at_panel = (
                (
                    await db.execute(
                        select(Connection.sharing).where(
                            (Connection.device_a_id == panel) | (Connection.device_b_id == panel)
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert sorted(at_panel) in (["shared", "shared"], ["exclusive"] * 3), at_panel
    finally:
        await rows.drop()


@pytest.mark.parametrize("target", ["shared", "exclusive"])
async def test_a_sharing_change_after_the_delete_of_a_lone_trunk_is_409(
    session_factory, monkeypatch, target
):
    """Review F2 (TOPO-SHARE-6): a lone s1-s2 trunk, which has no driverless device, so
    the walk under the keys reads no cable from the database. The change's first walk
    and execution read run; the delete of the trunk commits; then the change takes the
    keys. It reads the start cable again, finds it gone, and is refused with 409
    `sharing_chain_changed` instead of failing on the vanished row. In both directions."""
    rows = Cleanup(session_factory)
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    _panel_lab(rows, {s1: "Layer 2 Switch", s2: "Layer 2 Switch"}, monkeypatch)
    walked, deleted = asyncio.Event(), asyncio.Event()
    real_lock = link_sharing.lock_port_keys

    async def lock_after_the_delete(db, ports):
        walked.set()
        await deleted.wait()
        return await real_lock(db, ports)

    monkeypatch.setattr(link_sharing, "lock_port_keys", lock_after_the_delete)
    start = "exclusive" if target == "shared" else "shared"
    try:
        trunk = await rows.cable(s1, "t1", s2, "t1", sharing=start)

        async def _change():
            async with session_factory() as db:
                conn = await db.get(Connection, trunk)
                return await link_sharing.apply_sharing(db, conn, target, "admin", expected=[trunk])

        async def _delete():
            await walked.wait()
            try:
                async with session_factory() as db:
                    return await connection_service.delete_connection(db, trunk)
            finally:
                deleted.set()

        changed, removed = await asyncio.gather(_change(), _delete(), return_exceptions=True)
        assert removed is True, removed
        assert isinstance(changed, HTTPException), changed
        assert changed.status_code == 409, changed
        assert changed.detail["error"] == "sharing_chain_changed", changed.detail
        assert await _sharing_of(session_factory, [trunk]) == {}
    finally:
        await rows.drop()
