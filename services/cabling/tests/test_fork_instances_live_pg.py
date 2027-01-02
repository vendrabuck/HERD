"""Postgres-live proof that an instance is drawn once, whichever two writes of a fork meet
(TOPO-INST-1, TOPO-INST-2, TOPO-INST-3).

The real routes run on their own connections. SQLite, which `test_fork_instances.py` uses,
has no row lock, so nothing there waits. Here, at the same moment:

- two creates of a fork there is none of yet;
- the create that names the instances, and a draft, a save, or a restore of a canvas that
  lacks them;
- the prune of an instance that was given up, and a draft, a restore, or a create for the
  set before it, each of which still has it.

Every row is committed in a scratch schema of the test's own.
"""

import asyncio
import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.fork import ForkVersion, ReservationFork
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

HEADERS = {"X-Internal-Token": "fork-instances-live-token"}
ROUNDS = 25


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def stack(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", HEADERS["X-Internal-Token"])
    async with scratch_schema(PG_DSN, Base.metadata, "instances") as schema:
        engine = create_async_engine(
            PG_DSN,
            pool_size=10,
            connect_args={"server_settings": {"search_path": schema, "lock_timeout": "20s"}},
        )
        await assert_connected_schema(engine, schema)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def _get_db():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        transport = ASGITransport(app=app)
        try:
            async with AsyncClient(
                transport=transport, base_url="http://test", headers=HEADERS
            ) as client:
                yield client, sessions
        finally:
            app.dependency_overrides.pop(get_db, None)
            await engine.dispose()


class Fork:
    """A reservation of two instances, and the calls that write its fork."""

    def __init__(self, stack):
        (self.client, self.sessions), self.rid = stack, uuid.uuid4()
        self.vms = [str(uuid.uuid4()), str(uuid.uuid4())]

    async def create(self, *, named: bool = True, number: int = 1):
        body = {
            "reservation_id": str(self.rid),
            "member_device_ids": self.vms,
            "device_set_number": number,
            "instances": [{"id": d, "name": d} for d in self.vms] if named else [],
        }
        return await self.client.post("/internal/forks", json=body)

    async def draft(self, nodes=()):
        body = {"canvas_data": {"nodes": list(nodes), "edges": []}}
        return await self.client.put(f"/internal/forks/{self.rid}/canvas", json=body)

    async def save(self, nodes=()):
        body = {
            "canvas_data": {"nodes": list(nodes), "edges": []},
            "member_device_ids": self.vms,
            "device_set_number": 1,
        }
        return await self.client.post(f"/internal/forks/{self.rid}/save", json=body)

    async def restore(self, number: int = 1):
        async with self.sessions() as db:
            version = await db.scalar(
                select(ForkVersion.id)
                .join(ReservationFork, ReservationFork.id == ForkVersion.fork_id)
                .where(
                    ReservationFork.reservation_id == self.rid,
                    ForkVersion.version_number == number,
                )
            )
        return await self.client.post(f"/internal/forks/{self.rid}/versions/{version}/restore")

    async def prune(self, device_id: str):
        body = {"device_ids": [device_id], "device_set_number": 2}
        return await self.client.post(f"/internal/forks/{self.rid}/prune-devices", json=body)

    def node(self, device_id: str) -> dict:
        return {"id": f"n-{device_id}", "data": {"device": {"id": device_id, "name": "vm"}}}

    async def drawn(self) -> list[str]:
        async with self.sessions() as db:
            (draft,) = await db.scalars(
                select(ReservationFork.canvas_data).where(
                    ReservationFork.reservation_id == self.rid
                )
            )
        return sorted(n["data"]["device"]["id"] for n in (draft or {}).get("nodes", []))


async def _at_once(*calls) -> list[int]:
    return [answer.status_code for answer in await asyncio.gather(*calls)]


async def test_two_creates_at_once_draw_each_instance_once(stack):
    for _ in range(ROUNDS):
        fork = Fork(stack)
        assert await _at_once(fork.create(), fork.create()) == [201, 201]
        assert await fork.drawn() == sorted(fork.vms)


@pytest.mark.parametrize("first", ["create", "write"])
@pytest.mark.parametrize("way", ["draft", "save", "restore"])
async def test_a_canvas_without_them_never_undoes_the_drawing(stack, way, first):
    for turn in range(ROUNDS):
        fork = Fork(stack)
        await fork.create(named=False)
        calls = [fork.create(), getattr(fork, way)()]
        # Started a little apart, so that the two meet at every step of one another.
        calls[1 if first == "create" else 0] = _after(
            turn % 50 * 0.0005, calls[1 if first == "create" else 0]
        )
        created, written = await _at_once(*calls)
        # A save that comes after the drawing lacks them, and is refused (TOPO-INST-7).
        assert created == 201 and written in ((200, 409) if way == "save" else (200,))
        assert await fork.drawn() == sorted(fork.vms)


async def _after(seconds: float, call):
    await asyncio.sleep(seconds)
    return await call


@pytest.mark.parametrize("way", ["draft", "restore", "create"])
async def test_a_canvas_that_still_has_it_never_undoes_the_prune(stack, way):
    for turn in range(ROUNDS):
        fork = Fork(stack)
        await fork.create()
        gone, stays = fork.vms
        write = {
            "draft": lambda f=fork: f.draft([f.node(d) for d in f.vms]),
            "restore": fork.restore,
            "create": fork.create,
        }[way]
        pruned, written = await _at_once(fork.prune(gone), _after(turn % 50 * 0.0005, write()))
        assert pruned == 200
        assert written in ((201, 409) if way == "create" else (200,))
        assert await fork.drawn() == [stays]
