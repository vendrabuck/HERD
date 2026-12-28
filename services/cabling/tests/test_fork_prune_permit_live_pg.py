"""Postgres-live proof that a prune kept waiting for the fork's row is judged by the permit
as it stands when it gets the row (TOPO-PRUNE-5, issue #2379).

This is how a prune comes to be carried out late: it waits here for the row lock after its
caller gave up. The real routes run on their own connections. SQLite, which the unit suite
uses, has no `FOR UPDATE`, stores no time zone, and keeps whole seconds for `now()`; on
Postgres the permit is made of a `timestamptz` read back on another connection.

Every row is committed in a scratch schema of the test's own (issue #2245).
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.fork import (
    ForkConnection,
    ForkStatus_ARCHIVED,
    ForkVersion,
    ReservationFork,
)
from app.routes.forks import PRUNE_PERMIT_VOID
from app.services.fork_save_service import fork_prune_permit
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._fork_prune import prune_fork

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


HDR = {"X-Internal-Token": "test-internal-token"}
A, B = uuid.uuid4(), uuid.uuid4()
CANVAS = {
    "nodes": [
        {"id": "nA", "data": {"device": {"id": str(A)}}},
        {"id": "nB", "data": {"device": {"id": str(B)}}},
    ],
    "edges": [{"id": "e1", "source": "nA", "target": "nB"}],
}
WAITING = "a_prune_that_waits"
LIMIT = 15.0


class _Fork:
    def __init__(self, sessions, client):
        self.sessions, self.client = sessions, client
        self.reservation_id = uuid.uuid4()
        self._started: list[asyncio.Task] = []

    def start(self, call) -> asyncio.Task:
        task = asyncio.create_task(call)
        self._started.append(task)
        return task

    async def end(self):
        """Ends what a failed test left open: a transaction that still holds the fork's row
        would keep the scratch schema from being dropped."""
        for task in self._started:
            task.cancel()
        await asyncio.gather(*self._started, return_exceptions=True)

    async def store(self):
        async with self.sessions() as db:
            fork = ReservationFork(reservation_id=self.reservation_id, canvas_data=CANVAS)
            db.add(fork)
            await db.flush()
            wire = dict(device_a_id=A, port_a="p1", device_b_id=B, port_b="p1", edge_key="e1")
            db.add(ForkConnection(fork_id=fork.id, layer="L1", created_by="t", **wire))
            db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data=CANVAS))
            await db.commit()

    async def stored(self) -> tuple:
        async with self.sessions() as db:
            canvas = (await db.execute(select(ReservationFork.canvas_data))).scalar_one()
            wires = (await db.execute(select(ForkConnection.edge_key))).scalars().all()
            versions = (await db.execute(select(ForkVersion.version_number))).scalars().all()
            return canvas, sorted(wires), sorted(versions)

    async def permit(self) -> str:
        path = f"/internal/forks/{self.reservation_id}/prune-permit"
        resp = await self.client.post(path, headers=HDR)
        assert resp.status_code == 200, resp.text
        return resp.json()["permit"]

    async def permit_as_stored(self) -> str:
        async with self.sessions() as db:
            row = (await db.execute(select(ReservationFork))).scalar_one()
            return await fork_prune_permit(db, row)

    async def prune_b(self, permit: str):
        path = f"/internal/forks/{self.reservation_id}/prune-devices"
        body = {"device_ids": [str(B)], "permit": permit}
        return await self.client.post(path, json=body, headers=HDR)


@pytest.fixture
async def fork(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", HDR["X-Internal-Token"])
    async with scratch_schema(PG_DSN, Base.metadata, "prune_permit") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema, "application_name": WAITING}},
        )
        await assert_connected_schema(engine, schema)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def _get_db():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                made = _Fork(sessions, client)
                try:
                    await made.store()
                    yield made
                finally:
                    await made.end()
        finally:
            app.dependency_overrides.pop(get_db, None)
            await engine.dispose()


async def _until_one_waits_for_a_lock(fork, task):
    async def seen():
        while True:
            assert not task.done(), "the prune did not wait for the fork's row"
            async with fork.sessions() as db:
                sql = (
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :a AND wait_event_type = 'Lock'"
                )
                if await db.scalar(text(sql), {"a": WAITING}):
                    return
            await asyncio.sleep(0.02)

    await asyncio.wait_for(seen(), LIMIT)


async def test_a_prune_that_waited_for_the_row_while_a_newer_permit_was_given_is_refused(fork):
    before = await fork.stored()
    old = await fork.permit()
    holding, commit = asyncio.Event(), asyncio.Event()
    real_commit = AsyncSession.commit

    async def commit_when_told(self):
        holding.set()
        await commit.wait()
        await real_commit(self)

    # The newer permit's transaction holds the fork's row and has not committed.
    with patch.object(AsyncSession, "commit", new=commit_when_told):
        newer = fork.start(fork.permit())
        await asyncio.wait_for(holding.wait(), LIMIT)
        late = fork.start(fork.prune_b(old))
        await _until_one_waits_for_a_lock(fork, late)
        commit.set()
        permit, answer = await asyncio.wait_for(asyncio.gather(newer, late), LIMIT)

    assert (answer.status_code, answer.json()) == (412, {"detail": PRUNE_PERMIT_VOID})
    assert await fork.stored() == before
    # The newer one still lets a prune through.
    assert (await fork.prune_b(permit)).status_code == 200


async def test_of_many_prunes_that_waited_only_the_newest_permits_is_carried_out(fork):
    """Three attempts of one caller that gave up on each, all landing at once."""
    permits = [await fork.permit() for _ in range(3)]
    async with fork.sessions() as holder:
        await holder.execute(select(ReservationFork).with_for_update())
        prunes = [fork.start(fork.prune_b(p)) for p in permits]
        await _until_one_waits_for_a_lock(fork, prunes[-1])
        await holder.rollback()
        answers = await asyncio.wait_for(asyncio.gather(*prunes), LIMIT)
    assert [a.status_code for a in answers] == [412, 412, 200]


async def test_a_permit_is_good_on_another_connection_until_the_draft_is_stored(fork):
    permit = await fork.permit()
    path = f"/internal/forks/{fork.reservation_id}/canvas"
    # Stored exactly as it was, the draft changes nothing, and the permit stands.
    same = await fork.client.put(path, json={"canvas_data": CANVAS}, headers=HDR)
    assert same.status_code == 200, same.text
    assert await fork.permit_as_stored() == permit
    moved = {**CANVAS, "viewport": {"x": 1, "y": 1, "zoom": 1}}
    put = await fork.client.put(path, json={"canvas_data": moved}, headers=HDR)
    assert put.status_code == 200, put.text
    assert (await fork.prune_b(permit)).status_code == 412

    pruned = await prune_fork(fork.client, fork.reservation_id, [B], HDR)
    assert (pruned.status_code, pruned.json()["changed"]) == (200, True)
    canvas, wires, versions = await fork.stored()
    assert ([n["id"] for n in canvas["nodes"]], wires, versions) == (["nA"], [], [1, 2])


async def test_a_draft_that_began_at_a_void_permits_time_does_not_make_it_good_again(fork):
    """Its transaction began at the microsecond the first permit names, and it is stored
    after a newer permit voided that one."""
    async with fork.sessions() as draft:
        began = await draft.scalar(select(func.now()))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return began

        async with fork.sessions() as db:
            await db.execute(
                update(ReservationFork).values(updated_at=began - timedelta(seconds=1))
            )
            await db.commit()
        with patch("app.services.fork_save_service.datetime", new=Clock):
            void = await fork.permit()
        assert void.startswith(began.isoformat())
        newer = await fork.permit()
        row = (await draft.execute(select(ReservationFork).with_for_update())).scalar_one()
        row.canvas_data = {**CANVAS, "viewport": {"x": 1, "y": 1, "zoom": 1}}
        await draft.commit()
    before = await fork.stored()
    for permit in (void, newer):
        assert (await fork.prune_b(permit)).status_code == 412
    assert await fork.stored() == before


@pytest.mark.parametrize("stored_ahead", [timedelta(hours=-1), timedelta(hours=1)], ids=str)
async def test_a_write_takes_its_own_time_unless_the_stored_one_is_later(fork, stored_ahead):
    """The fork read answers `updated_at`, so it stays the time of the last write: of its
    transaction, or one microsecond past a stored time that is ahead of the clock."""
    async with fork.sessions() as db:
        began = await db.scalar(select(func.now()))
        await db.execute(update(ReservationFork).values(updated_at=began + stored_ahead))
        await db.commit()
    async with fork.sessions() as db:
        began, row = (await db.execute(select(func.now(), ReservationFork))).one()
        stored = row.updated_at
        row.canvas_data = {**CANVAS, "viewport": {"x": 1, "y": 1, "zoom": 1}}
        await db.commit()
    async with fork.sessions() as db:
        written = await db.scalar(select(ReservationFork.updated_at))
    assert written == max(began, stored + timedelta(microseconds=1))


@pytest.mark.parametrize("held", ["archived", "ahead"])
async def test_a_permit_waits_for_a_writer_and_reads_what_it_committed(fork, held):
    """A permit asked for while another transaction holds the fork's row: of one that
    archives the fork, no permit is given; past a stored time ahead of this host's clock,
    the permit still moves forward."""
    ahead = datetime.now(timezone.utc) + timedelta(days=1)
    values = {"status": ForkStatus_ARCHIVED} if held == "archived" else {"updated_at": ahead}
    path = f"/internal/forks/{fork.reservation_id}/prune-permit"
    async with fork.sessions() as holder:
        await holder.execute(update(ReservationFork).values(**values))
        asked = fork.start(fork.client.post(path, headers=HDR))
        await _until_one_waits_for_a_lock(fork, asked)
        await holder.commit()
        answer = await asyncio.wait_for(asked, LIMIT)
    if held == "archived":
        assert answer.status_code == 409, answer.text
        return
    assert datetime.fromisoformat(answer.json()["permit"].split("/")[0]) > ahead
