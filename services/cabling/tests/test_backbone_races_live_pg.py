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

An ``asyncio.Barrier`` holds each writer right after its check (the claim check, or
the count of forks) until the other writer has passed its own check too, or half a
second has passed. With the keys, the second writer is still waiting for them, so the
first commits alone; without them, both checks read the state before either commit.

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
from app.schemas.fork import ForkSaveRequest
from app.services import fork_save_service, link_sharing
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
