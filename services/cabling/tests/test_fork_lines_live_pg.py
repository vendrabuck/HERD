"""Postgres-live coverage of matching a fork's wires to its lines (issues #2283 and
#2240, TOPO-FORK-27, TOPO-PRUNE-1).

``test_fork_lines.py`` holds the whole table on SQLite. This file runs the steps that
rewrite stored rows in place (a save that keeps a cable under a new line, a prune that
releases, re-keys, or regroups) through the real routes against a real Postgres, where the
fork row is locked ``FOR UPDATE``, the unique constraint on a fork's cables holds between
the release and the build, and ``link_paths`` is stored as the engine stores a missing
JSON value. Same env contract as the other live suites (``herd_common.pg_live_suite``):
``HERD_TEST_PG_DSN`` names the database, unset skips, ``HERD_TEST_PG_REQUIRED`` turns a
skip into an error.

Each test writes rows for devices of its own only: its cables, its fork, and a second fork
with the same line ids on other cables, which it asserts unchanged with every other fork
the database held, and deletes its own in a finally.
"""

from __future__ import annotations

import uuid

import pytest
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, null, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._fork_prune import prune_fork

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


# See test_fork_port_claim_race_live_pg.py: the suite runs with no schema on its models,
# and reaches the migrated tables through the connection's search_path.
CABLING_SCHEMA = "cabling"
_CONNECT_ARGS = {"server_settings": {"search_path": CABLING_SCHEMA}}
HDR = {"X-Internal-Token": "fork-lines-live-token"}


@pytest.fixture
async def sessions():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, CABLING_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Lab:
    """A on p1, B on p2, and C on p3 of one switch, and a client of the routes."""

    def __init__(self, sessions, client):
        self.sessions, self.client = sessions, client
        self.a, self.b, self.c, self.switch = (uuid.uuid4() for _ in range(4))
        self.members = [str(d) for d in (self.a, self.b, self.c)]
        self.forks: list[uuid.UUID] = []  # the forks under test
        self.foreign: uuid.UUID | None = None

    async def cable(self) -> None:
        async with self.sessions() as db:
            for device, port in ((self.a, "p1"), (self.b, "p2"), (self.c, "p3")):
                db.add(
                    Connection(
                        device_a_id=device,
                        port_a="e0",
                        device_b_id=self.switch,
                        port_b=port,
                        connection_type="L1",
                        created_by="fork-lines-live",
                    )
                )
            await db.commit()

    def canvas(self, edge_id: str, target: uuid.UUID) -> dict:
        return {
            "nodes": [{"id": f"n-{d}", "data": {"device": {"id": d}}} for d in self.members],
            "edges": [{"id": edge_id, "source": f"n-{self.a}", "target": f"n-{target}"}],
        }

    async def post(self, path: str, **body) -> dict:
        resp = await self.client.post(f"/internal/forks{path}", json=body, headers=HDR)
        assert resp.status_code in (200, 201), resp.text
        return resp.json()

    async def fork(self, *canvases) -> uuid.UUID:
        rid = uuid.uuid4()
        self.forks.append(rid)
        await self.post("", reservation_id=str(rid), member_device_ids=self.members)
        for canvas in canvases:
            await self.save(rid, canvas)
        return rid

    async def save(self, rid, canvas) -> dict:
        return await self.post(f"/{rid}/save", canvas_data=canvas, member_device_ids=self.members)

    async def prune(self, rid, device) -> dict:
        resp = await prune_fork(self.client, rid, [device], HDR)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def read(self, rid) -> dict:
        """Each switch port the fork wires, with the key the fork read answers for it."""
        resp = await self.client.get(f"/internal/forks/{rid}", headers=HDR)
        assert resp.status_code == 200, resp.text
        return {
            (w["port_a"] if w["device_a_id"] == str(self.switch) else w["port_b"]): w["edge_key"]
            for w in resp.json()["connections"]
        }

    async def stored(self, rid) -> dict:
        async with self.sessions() as db:
            rows = await db.execute(
                select(
                    ForkConnection.device_a_id,
                    ForkConnection.port_a,
                    ForkConnection.device_b_id,
                    ForkConnection.port_b,
                    ForkConnection.edge_key,
                )
                .join(ReservationFork, ForkConnection.fork_id == ReservationFork.id)
                .where(ReservationFork.reservation_id == rid)
            )
            return {
                (r.port_a if r.device_a_id == self.switch else r.port_b): r.edge_key for r in rows
            }

    async def as_before_the_change(self, rid, *, port: str, edge_id: str, paths: bool) -> None:
        """Leave ``edge_id`` on the row of one switch port, as a save before #2283 did, and
        without ``paths`` take the version's link paths off, as before migration 0017."""
        async with self.sessions() as db:
            fork_id = await db.scalar(
                select(ReservationFork.id).where(ReservationFork.reservation_id == rid)
            )
            for far in (ForkConnection.port_a, ForkConnection.port_b):
                await db.execute(
                    update(ForkConnection)
                    .where(ForkConnection.fork_id == fork_id, far == port)
                    .values(edge_key=edge_id)
                )
            if not paths:
                await db.execute(
                    update(ForkVersion)
                    .where(ForkVersion.fork_id == fork_id)
                    .values(link_paths=null())
                )
            await db.commit()

    async def others(self) -> list[tuple]:
        """Every wire of every fork in the database that is not under test."""
        async with self.sessions() as db:
            rows = await db.execute(
                select(ForkConnection.id, ForkConnection.edge_key, ForkConnection.port_b)
                .join(ReservationFork, ForkConnection.fork_id == ReservationFork.id)
                .where(ReservationFork.reservation_id.not_in(self.forks))
            )
            return sorted((str(i), key or "", port) for i, key, port in rows)

    async def seed_foreign(self) -> None:
        """A fork of another reservation whose wires carry the same line ids, one of them
        on a device under test."""
        self.foreign = uuid.uuid4()
        async with self.sessions() as db:
            fork = ReservationFork(reservation_id=self.foreign)
            db.add(fork)
            await db.flush()
            db.add(ForkVersion(fork_id=fork.id, version_number=1))
            for key in ("e1", "e2"):
                db.add(
                    ForkConnection(
                        fork_id=fork.id,
                        device_a_id=uuid.uuid4(),
                        port_a="e0",
                        device_b_id=self.b,
                        port_b=f"foreign-{key}",
                        layer="L1",
                        edge_key=key,
                        created_by="fork-lines-live",
                    )
                )
            await db.commit()

    async def remove(self) -> None:
        async with self.sessions() as db:
            await db.execute(
                delete(ReservationFork).where(
                    ReservationFork.reservation_id.in_([*self.forks, self.foreign])
                )
            )
            await db.execute(delete(Connection).where(Connection.device_b_id == self.switch))
            await db.commit()


@pytest.fixture
async def lab(sessions, monkeypatch):
    async def _get_db():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(settings, "internal_api_token", HDR["X-Internal-Token"])
    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        made = Lab(sessions, client)
        try:
            await made.cable()
            await made.seed_foreign()
            before = await made.others()
            assert len(before) >= 2
            yield made
            assert await made.others() == before, "a wire of another fork changed"
        finally:
            await made.remove()
            app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_a_line_drawn_again_keeps_its_cables_and_goes_whole_with_its_device(lab):
    rid = await lab.fork(lab.canvas("e1", lab.b))
    again = await lab.save(rid, lab.canvas("e1x", lab.b))
    assert (again["released"], again["built"], again["unchanged_count"]) == ([], [], 2)
    assert await lab.stored(rid) == {"p1": "e1x", "p2": "e1x"}
    pruned = await lab.prune(rid, lab.b)
    assert (pruned["changed"], len(pruned["released"])) == (True, 2)
    assert await lab.stored(rid) == {}
    assert (await lab.prune(rid, lab.b))["changed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("paths", [True, False], ids=["paths_stored", "no_paths_stored"])
async def test_a_line_whose_rows_carry_an_old_id_goes_whole_with_its_device(lab, paths):
    """No save since the change: one of the two rows still carries the first id."""
    rid = await lab.fork(lab.canvas("e1", lab.b), lab.canvas("e1x", lab.b))
    await lab.as_before_the_change(rid, port="p1", edge_id="e1", paths=paths)
    assert await lab.read(rid) == {"p1": "e1x", "p2": "e1x"}
    pruned = await lab.prune(rid, lab.b)
    assert (pruned["changed"], len(pruned["released"])) == (True, 2)
    assert await lab.stored(rid) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("paths", [True, False], ids=["paths_stored", "no_paths_stored"])
async def test_a_moved_far_end_is_one_line_at_once_and_after_an_old_save(lab, paths):
    rid = await lab.fork(lab.canvas("e1", lab.b))
    moved = await lab.save(rid, lab.canvas("e2", lab.c))
    assert (len(moved["released"]), len(moved["built"]), moved["unchanged_count"]) == (1, 1, 1)
    assert await lab.stored(rid) == {"p1": "e2", "p3": "e2"}

    await lab.as_before_the_change(rid, port="p1", edge_id="e1", paths=paths)
    assert await lab.stored(rid) == {"p1": "e1", "p3": "e2"}
    assert await lab.read(rid) == {"p1": "e2", "p3": "e2"}
    pruned = await lab.prune(rid, lab.b)
    assert (pruned["changed"], pruned["released"], pruned["version_number"]) == (True, [], 4)
    assert await lab.stored(rid) == {"p1": "e2", "p3": "e2"}
    assert (await lab.prune(rid, lab.b))["changed"] is False
