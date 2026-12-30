"""Postgres-live proof that a fork write and a higher number of the reservation's device set
wait for each other, and that the later of the two is judged by the earlier (TOPO-ORDER-3).

The real routes run on their own connections. SQLite, which `test_fork_device_set.py` uses,
has no row lock. Here:

- every kind of write waits for a higher number that is not committed yet, and is refused
  once it is, or carried out when that transaction is given up;
- a higher number waits for every kind of write that is not committed yet;
- a write that lost its version number takes the number of its set again;
- a save and a create take the number before the locks of the ports;
- twenty numbers at once leave the highest.

Every row is committed in a scratch schema of the test's own (issue #2245).
"""

import asyncio
import random
import uuid
from contextlib import asynccontextmanager

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkDeviceSet, ForkVersion, ReservationFork
from app.services import fork_service, version_service
from app.services.fork_device_set import take_device_set
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

APPLICATION = "fork-device-set-live"
HEADERS = {"X-Internal-Token": "fork-device-set-live-token"}
KINDS = ("save", "prune", "create")
LIMIT = 20


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class Fork:
    """Two devices and the cable between them. Its fork draws and wires the cable, unless
    the test is about the create. The number told so far is 4."""

    def __init__(self, client, sessions):
        self.client, self.sessions, self.rid = client, sessions, uuid.uuid4()
        self.a, self.b, self.topology = (uuid.uuid4() for _ in range(3))
        self._started: list[asyncio.Task] = []

    @property
    def canvas(self) -> dict:
        return {
            "nodes": [
                {"id": f"n{i}", "data": {"device": {"id": str(d)}}}
                for i, d in enumerate((self.a, self.b))
            ],
            "edges": [{"id": "e0", "source": "n0", "target": "n1"}],
        }

    async def make(self, kind: str):
        async with self.sessions() as db:
            wire = dict(device_a_id=self.a, port_a="a0", device_b_id=self.b, port_b="b0")
            db.add(Connection(**wire, created_by="t"))
            if kind != "create":
                fork = ReservationFork(reservation_id=self.rid, canvas_data=self.canvas)
                db.add(fork)
                await db.flush()
                db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data=self.canvas))
                if kind == "prune":
                    db.add(
                        ForkConnection(
                            fork_id=fork.id, layer="L1", edge_key="e0", created_by="t", **wire
                        )
                    )
            await take_device_set(db, self.rid, 4)
            await db.commit()
        return self

    async def write(self, kind: str, number: int):
        body: dict = {"device_set_number": number}
        base = "/internal/forks"
        if kind == "prune":
            body["device_ids"] = [str(self.b)]
            return await self.client.post(f"{base}/{self.rid}/prune-devices", json=body)
        body["member_device_ids"] = [str(self.a), str(self.b)]
        if kind == "create":
            return await self.client.post(base, json={"reservation_id": str(self.rid), **body})
        body["canvas_data"] = self.canvas
        return await self.client.post(f"{base}/{self.rid}/save", json=body)

    async def tell(self, number: int):
        path = f"/internal/forks/{self.rid}/device-set"
        return await self.client.put(path, json={"device_set_number": number})

    def start(self, call) -> asyncio.Task:
        task = asyncio.create_task(call)
        self._started.append(task)
        return task

    async def end(self):
        for task in self._started:
            task.cancel()
        await asyncio.gather(*self._started, return_exceptions=True)

    async def told(self) -> int:
        async with self.sessions() as db:
            return await db.scalar(select(ForkDeviceSet.number))

    async def stored(self) -> tuple:
        async with self.sessions() as db:
            draft = (await db.execute(select(ReservationFork.canvas_data))).scalars().all()
            wires = (await db.execute(select(ForkConnection.id))).scalars().all()
            versions = (await db.execute(select(ForkVersion.version_number))).scalars().all()
            return draft, sorted(wires), sorted(versions)

    async def one_waits_for_a_lock(self, task: asyncio.Task):
        query = text(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"
            " AND wait_event_type = 'Lock' AND datname = current_database()"
        )

        async def seen():
            while True:
                assert not task.done(), f"it did not wait: {task}"
                async with self.sessions() as db:
                    if await db.scalar(query, {"name": APPLICATION}):
                        return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(seen(), LIMIT)


@pytest.fixture
async def make_fork(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", HEADERS["X-Internal-Token"])
    async with scratch_schema(PG_DSN, Base.metadata, "device_set") as schema:
        engine = create_async_engine(
            PG_DSN,
            pool_size=25,
            connect_args={
                "server_settings": {
                    "search_path": schema,
                    "application_name": APPLICATION,
                    "lock_timeout": f"{LIMIT}s",
                }
            },
        )
        await assert_connected_schema(engine, schema)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def _get_db():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        made: list[Fork] = []
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        try:
            async with AsyncClient(
                transport=transport, base_url="http://test", headers=HEADERS
            ) as client:

                async def make(kind: str) -> Fork:
                    made.append(Fork(client, sessions))
                    return await made[-1].make(kind)

                try:
                    yield make
                finally:
                    for fork in made:
                        await fork.end()
        finally:
            app.dependency_overrides.pop(get_db, None)
            await engine.dispose()


def _is_refusal(resp, told: int) -> bool:
    detail = resp.json().get("detail")
    return (
        resp.status_code == 409
        and isinstance(detail, dict)
        and (detail["error"], detail["number"]) == (FORK_DEVICE_SET_CHANGED_ERROR, told)
    )


@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_waits_for_a_higher_number_and_is_refused_once_it_is_told(make_fork, kind):
    fork = await make_fork(kind)
    before = await fork.stored()
    async with fork.sessions() as edit:
        await take_device_set(edit, fork.rid, 5)
        late = fork.start(fork.write(kind, 4))
        await fork.one_waits_for_a_lock(late)
        await edit.commit()
        answer = await asyncio.wait_for(late, LIMIT)
    assert _is_refusal(answer, 5), answer.text
    assert (await fork.stored(), await fork.told()) == (before, 5)
    # The same write for the set there is now.
    assert (await fork.write(kind, 5)).status_code in (200, 201)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_that_waited_for_a_number_given_up_is_carried_out(make_fork, kind):
    fork = await make_fork(kind)
    async with fork.sessions() as edit:
        await take_device_set(edit, fork.rid, 5)
        late = fork.start(fork.write(kind, 4))
        await fork.one_waits_for_a_lock(late)
        await edit.rollback()
        answer = await asyncio.wait_for(late, LIMIT)
    assert answer.status_code in (200, 201), answer.text
    assert await fork.told() == 4


@asynccontextmanager
async def _held_before_its_commit(monkeypatch, kind):
    """The next write of `kind` stops when everything it writes is sent and nothing is
    committed. Gives (reached, go)."""
    reached, go = asyncio.Event(), asyncio.Event()
    if kind == "create":
        module, name = fork_service, "_snapshot_connections"
    else:
        module, name = version_service, "commit_in_time"
    real = getattr(module, name)

    async def held(db, *args):
        if kind == "create":
            await real(db, *args)
        await db.flush()
        reached.set()
        await asyncio.wait_for(go.wait(), LIMIT)
        if kind != "create":
            await real(db, *args)

    with monkeypatch.context() as patched:
        patched.setattr(module, name, held)
        yield reached, go


@pytest.mark.parametrize("kind", KINDS)
async def test_a_higher_number_waits_for_a_write_under_way(make_fork, monkeypatch, kind):
    fork = await make_fork(kind)
    async with _held_before_its_commit(monkeypatch, kind) as (reached, go):
        write = fork.start(fork.write(kind, 4))
        await asyncio.wait_for(reached.wait(), LIMIT)
        told = fork.start(fork.tell(5))
        await fork.one_waits_for_a_lock(told)
        go.set()
        answers = await asyncio.wait_for(asyncio.gather(write, told), LIMIT)
    assert answers[0].status_code in (200, 201), answers[0].text
    assert (answers[1].status_code, await fork.told()) == (204, 5)


@pytest.mark.parametrize("kind", ["save", "prune"])
async def test_a_write_that_lost_its_version_number_takes_the_number_again(
    make_fork, monkeypatch, kind
):
    """The rollback gives up the number with the fork's row, and a higher one may be told
    before the second try."""
    fork = await make_fork(kind)
    before = await fork.stored()
    real, tries = version_service.commit_in_time, []

    async def lose_the_first(db, fork_id, apply_by):
        tries.append(1)
        if len(tries) == 1:
            await db.rollback()
            assert (await fork.tell(5)).status_code == 204
            raise IntegrityError("version number taken", None, Exception())
        await real(db, fork_id, apply_by)

    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    answer = await asyncio.wait_for(fork.write(kind, 4), LIMIT)
    assert _is_refusal(answer, 5), answer.text
    assert (len(tries), await fork.stored()) == (1, before)


async def test_a_save_and_a_create_take_the_number_before_the_ports(make_fork, monkeypatch):
    """One order for both, so neither ends up waiting for the other. Each takes it once: an
    edit's call does not wait for the path choice and the routing check of a save."""
    order: dict[str, list[str]] = {}
    for kind in ("save", "create"):
        fork = await make_fork(kind)
        sent = order.setdefault(kind, [])

        def listen(_conn, _cursor, statement, *_rest, sent=sent):
            sent.append(statement)

        engine = fork.sessions.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", listen)
        if kind == "create":
            # A parent that draws the cable, so the create claims its ports.
            async def parent(*_args, canvas=fork.canvas):
                return canvas, None

            monkeypatch.setattr(fork_service, "_resolve_parent_canvas", parent)
        answer = await fork.write(kind, 4)
        event.remove(engine, "before_cursor_execute", listen)
        assert answer.status_code in (200, 201), answer.text
        async with fork.sessions() as db:
            await db.execute(text("DELETE FROM fork_connections"))
            await db.commit()
    for kind, sent in order.items():
        numbers = [i for i, sql in enumerate(sent) if "INSERT INTO fork_device_sets" in sql]
        ports = [i for i, sql in enumerate(sent) if "pg_advisory_xact_lock" in sql]
        assert len(numbers) == 1 and ports and numbers[0] < min(ports), (kind, sent)


async def test_of_twenty_numbers_at_once_the_highest_stays(make_fork):
    fork = await make_fork("save")
    numbers = list(range(5, 25))
    random.shuffle(numbers)
    answers = await asyncio.gather(*(fork.tell(n) for n in numbers))
    assert {a.status_code for a in answers} <= {204, 409}
    assert answers[numbers.index(24)].status_code == 204
    assert await fork.told() == 24
