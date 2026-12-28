"""The order and the time limit of a fork's canvas writes between real connections (issues
#2425 and #2426; TOPO-ORDER-1, TOPO-ORDER-2).

`test_fork_write_order.py` tries every arrival order on SQLite, which has no row lock and
no advisory lock. Here the real routes run on Postgres, each request on a connection of its
own, and a write is held at a named place while the other one runs:

- a save held between path choice and the fork's row lock while a newer draft commits;
- every kind of write queued on the row lock of every kind of newer one not committed yet;
- a save held at the port-claim lock until its `apply_by` has passed;
- the retry of a save that lost its version number, beside a newer draft;
- an archive queued behind a write;
- twenty drafts of one session let go at once;
- a refused write beside a prune's permit, which names the time of the fork's row.

Env contract: `HERD_TEST_PG_DSN` and `HERD_TEST_PG_REQUIRED` (herd_common.pg_live_suite).
Each test works in a scratch schema of its own, dropped after it, so no sweep of a running
stack sees its forks.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkCanvasMark, ForkVersion
from app.routes import forks
from app.services import fork_save_service, fork_write_order, version_service
from app.services.fork_write_order import FORK_CANVAS_SUPERSEDED_DETAIL, FORK_WRITE_EXPIRED_DETAIL
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

APPLICATION = "fork-write-order-live"
TOKEN = "fork-write-order-live-token"
HEADERS = {"X-Internal-Token": TOKEN}
SESSION = uuid.uuid4()
KINDS = ("draft", "save", "restore")
WAIT_SECONDS = 20


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def sessions():
    async with scratch_schema(PG_DSN, Base.metadata, "write_order") as schema:
        engine = create_async_engine(
            PG_DSN,
            pool_size=25,
            connect_args={
                "server_settings": {
                    "search_path": schema,
                    "application_name": APPLICATION,
                    # A test that lost its way fails on this and not on the suite's timeout.
                    "lock_timeout": f"{WAIT_SECONDS}s",
                }
            },
        )
        try:
            await assert_connected_schema(engine, schema)
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()


@pytest.fixture
async def client(sessions, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)

    async def _db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", headers=HEADERS) as ac:
        yield ac
    app.dependency_overrides.clear()


class Fork:
    """An ACTIVE fork of three devices. Version 1 has no line and stands at x = -1; the
    canvas numbered n draws one line and stands at x = n."""

    async def make(self, client, sessions):
        self.client, self.sessions = client, sessions
        self.devices = [uuid.uuid4() for _ in range(2)]
        a, b = self.devices
        async with sessions() as db:
            db.add(
                Connection(device_a_id=a, port_a="a0", device_b_id=b, port_b="b0", created_by="t")
            )
            await db.commit()
        self.rid = uuid.uuid4()
        made = await client.post(
            "/internal/forks",
            json={"reservation_id": str(self.rid), "member_device_ids": self.members},
        )
        assert made.status_code == 201, made.text
        self.id = uuid.UUID(made.json()["fork_id"])
        saved = await self.write("save", -1, session=None, lines=False)
        assert saved.status_code == 200, saved.text
        detail = await self.read()
        self.first = next(v["id"] for v in detail["versions"] if v["version_number"] == 2)
        return self

    @property
    def members(self) -> list[str]:
        return [str(d) for d in self.devices]

    def canvas(self, x: int, lines: bool = True) -> dict:
        return {
            "nodes": [
                {
                    "id": f"n{i}",
                    "position": {"x": x, "y": 0},
                    "data": {"device": {"id": str(device)}},
                }
                for i, device in enumerate(self.devices)
            ],
            "edges": [{"id": "e0", "source": "n0", "target": "n1"}] if lines else [],
        }

    async def write(self, kind, number, session=SESSION, apply_by=None, lines=True):
        body: dict = {}
        if session is not None:
            body["write_order"] = {"session_id": str(session), "number": number}
        if apply_by is not None:
            body["apply_by"] = apply_by.isoformat()
        base = f"/internal/forks/{self.rid}"
        if kind == "restore":
            return await self.client.post(f"{base}/versions/{self.first}/restore", json=body)
        body["canvas_data"] = self.canvas(number, lines)
        if kind == "draft":
            return await self.client.put(f"{base}/canvas", json=body)
        body["member_device_ids"] = self.members
        return await self.client.post(f"{base}/save", json=body)

    async def read(self) -> dict:
        resp = await self.client.get(f"/internal/forks/{self.rid}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def x(self) -> int:
        return (await self.read())["canvas_data"]["nodes"][0]["position"]["x"]

    async def marks(self) -> dict:
        async with self.sessions() as db:
            rows = await db.execute(select(ForkCanvasMark.session_id, ForkCanvasMark.number))
            return dict(rows.all())

    async def state(self):
        detail = await self.read()
        detail.pop("updated_at")
        return detail, await self.marks()


@pytest.fixture
async def fork(client, sessions):
    return await Fork().make(client, sessions)


class Gate:
    """A place in the code where one call stops until it is let go."""

    def __init__(self) -> None:
        self.reached, self.open = asyncio.Event(), asyncio.Event()

    async def stop_here(self) -> None:
        self.reached.set()
        await asyncio.wait_for(self.open.wait(), WAIT_SECONDS)

    async def is_reached(self) -> None:
        await asyncio.wait_for(self.reached.wait(), WAIT_SECONDS)


@pytest.fixture
def before_commit(monkeypatch):
    """Stops the next write just before its commit, its row lock and its mark held."""
    gate, real = Gate(), fork_write_order.commit_in_time

    async def held(db, apply_by):
        if not gate.reached.is_set():
            await db.flush()
            await gate.stop_here()
        await real(db, apply_by)

    for module in (forks, version_service):
        monkeypatch.setattr(module, "commit_in_time", held)
    return gate


async def _waiting_on_a_lock(sessions, count: int = 1) -> None:
    """Until `count` connections of this suite wait for a lock in Postgres."""
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"
        " AND wait_event_type = 'Lock' AND datname = current_database()"
    )
    async with sessions() as db:
        while (await db.scalar(query, {"name": APPLICATION})) < count:
            assert asyncio.get_running_loop().time() < deadline, "nothing waits on a lock"
            await db.rollback()
            await asyncio.sleep(0.02)


def _refused(resp, detail) -> bool:
    return (resp.status_code, resp.json()) == (409, {"detail": detail})


async def test_a_save_held_before_the_row_lock_does_not_replace_a_newer_draft(fork, monkeypatch):
    gate, real = Gate(), forks.resolve_canvas_wiring

    async def held(*args, **kwargs):
        resolved = await real(*args, **kwargs)
        await gate.stop_here()
        return resolved

    monkeypatch.setattr(forks, "resolve_canvas_wiring", held)
    save = asyncio.create_task(fork.write("save", 5))
    await gate.is_reached()
    assert (await fork.write("draft", 6)).status_code == 200
    before = await fork.state()
    gate.open.set()
    assert _refused(await save, FORK_CANVAS_SUPERSEDED_DETAIL)
    assert await fork.state() == before
    assert await fork.x() == 6


@pytest.mark.parametrize("waits", KINDS)
@pytest.mark.parametrize("holds", KINDS)
async def test_an_older_write_queued_behind_a_newer_one_is_refused(
    fork, sessions, before_commit, holds, waits
):
    newer = asyncio.create_task(fork.write(holds, 6))
    await before_commit.is_reached()
    older = asyncio.create_task(fork.write(waits, 5))
    await _waiting_on_a_lock(sessions)
    before_commit.open.set()
    assert (await newer).status_code == 200
    assert _refused(await older, FORK_CANVAS_SUPERSEDED_DETAIL)
    assert await fork.x() == (-1 if holds == "restore" else 6)
    assert await fork.marks() == {SESSION: 6}


async def test_a_write_of_another_session_queued_behind_one_is_taken_after_it(
    fork, sessions, before_commit
):
    """ADR 0006: between two sessions the one stored last stays, whatever its number."""
    other = uuid.uuid4()
    first = asyncio.create_task(fork.write("draft", 6))
    await before_commit.is_reached()
    second = asyncio.create_task(fork.write("save", 1, session=other))
    await _waiting_on_a_lock(sessions)
    before_commit.open.set()
    assert ((await first).status_code, (await second).status_code) == (200, 200)
    assert await fork.x() == 1
    assert await fork.marks() == {SESSION: 6, other: 1}


async def test_a_save_that_waits_for_its_ports_past_its_time_stores_nothing(
    fork, sessions, monkeypatch
):
    """In time at the row lock, late once another save gives up the lock of the port."""
    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    clock = {"now": now}
    monkeypatch.setattr(fork_write_order, "_utc_now", lambda: clock["now"])
    before = await fork.state()
    a, b = fork.devices
    wire = fork_save_service.WireSpec(
        device_a_id=a,
        port_a="a0",
        device_b_id=b,
        port_b="b0",
        layer="L1",
        physical_connection_id=None,
    )
    async with sessions() as holder:
        await fork_save_service.lock_port_claims(holder, [wire])
        save = asyncio.create_task(fork.write("save", 5, apply_by=now + timedelta(seconds=20)))
        await _waiting_on_a_lock(sessions)
        clock["now"] = now + timedelta(seconds=20, microseconds=1)
        await holder.rollback()
        resp = await save
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)
    assert await fork.state() == before


async def test_a_save_that_tries_again_holds_the_row_before_its_mark(fork, sessions, monkeypatch):
    """The rollback of a lost version number gives up the fork's row. Raising the mark
    without taking it again would let a newer draft take the row and wait for the mark,
    while the save waits for the row: Postgres ends one of the two."""
    real_commit, real_turn = version_service.commit_in_time, fork_save_service.take_turn
    commits, turns, gate = [], [], Gate()

    async def lose_the_first(db, apply_by):
        commits.append(1)
        if len(commits) == 1:
            await db.rollback()
            async with sessions() as other:
                other.add(ForkVersion(fork_id=fork.id, version_number=3))
                await other.commit()
            raise IntegrityError("version number taken", None, Exception())
        await real_commit(db, apply_by)

    async def turn(*args):
        await real_turn(*args)
        turns.append(1)
        if len(turns) == 2:
            await gate.stop_here()

    # The session has a mark already: adding its first one would lock the fork's row too,
    # through the foreign key.
    assert (await fork.write("draft", 1)).status_code == 200
    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    monkeypatch.setattr(fork_save_service, "take_turn", turn)
    sent: list[str] = []
    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", lambda *args: sent.append(args[2]))
    save = asyncio.create_task(fork.write("save", 5))
    await gate.is_reached()
    # Said by a statement of its own, and not left to the write of the canvas, which takes
    # the lock too only for as long as the session flushes it before the mark.
    marks = [i for i, sql in enumerate(sent) if sql.startswith("INSERT INTO fork_canvas_marks")]
    locks = [i for i, sql in enumerate(sent) if sql.rstrip().endswith("FOR UPDATE")]
    assert len(marks) == 2 and marks[0] < locks[-1] < marks[1], sent
    draft = asyncio.create_task(fork.write("draft", 6))
    await _waiting_on_a_lock(sessions)
    gate.open.set()
    saved, drafted = await save, await draft
    assert (saved.status_code, saved.json()["version_number"]) == (200, 4), saved.text
    assert drafted.status_code == 200, drafted.text
    assert await fork.x() == 6
    assert await fork.marks() == {SESSION: 6}


async def test_an_archive_queued_behind_a_write_leaves_no_mark(fork, sessions, before_commit):
    draft = asyncio.create_task(fork.write("draft", 6))
    await before_commit.is_reached()
    archive = asyncio.create_task(fork.client.post(f"/internal/forks/{fork.rid}/archive"))
    await _waiting_on_a_lock(sessions)
    before_commit.open.set()
    assert ((await draft).status_code, (await archive).status_code) == (200, 200)
    assert await fork.marks() == {}
    assert await fork.x() == 6


async def test_of_twenty_drafts_at_once_the_newest_stays(fork):
    numbers = list(range(1, 21))
    random.shuffle(numbers)
    answers = await asyncio.gather(*(fork.write("draft", n) for n in numbers))
    taken = {n for n, resp in zip(numbers, answers, strict=True) if resp.status_code == 200}
    assert 20 in taken
    for n, resp in zip(numbers, answers, strict=True):
        assert n in taken or _refused(resp, FORK_CANVAS_SUPERSEDED_DETAIL), (n, resp.text)
    assert await fork.x() == 20
    assert await fork.marks() == {SESSION: 20}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("why", ["older", "late at the row lock", "late at the commit"])
async def test_a_refused_write_leaves_a_prunes_permit_good(fork, monkeypatch, why, kind):
    """TOPO-PRUNE-5: the permit names the time of the fork's row, which every write that is
    stored moves. One refused for its order or its time moves nothing, also when its canvas
    was already sent to the database, so the prune that was permitted is carried out."""
    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    clock, real = {"now": now}, fork_write_order.commit_in_time

    async def late_commit(db, apply_by):
        await db.flush()
        clock["now"] = now + timedelta(seconds=2)
        await real(db, apply_by)

    assert (await fork.write("save", 6)).status_code == 200
    permit = await fork.client.post(f"/internal/forks/{fork.rid}/prune-permit")
    before = await fork.read(), await fork.marks()
    monkeypatch.setattr(fork_write_order, "_utc_now", lambda: clock["now"])
    if why == "late at the commit":
        for module in (forks, version_service):
            monkeypatch.setattr(module, "commit_in_time", late_commit)
    if why == "older":
        refused = await fork.write(kind, 5)
        assert _refused(refused, FORK_CANVAS_SUPERSEDED_DETAIL), refused.text
    else:
        limit = now + timedelta(seconds=1 if why == "late at the commit" else -1)
        refused = await fork.write(kind, 7, apply_by=limit)
        assert _refused(refused, FORK_WRITE_EXPIRED_DETAIL), refused.text
    # `updated_at` included.
    assert (await fork.read(), await fork.marks()) == before
    pruned = await fork.client.post(
        f"/internal/forks/{fork.rid}/prune-devices",
        json={"device_ids": fork.members[1:], "permit": permit.json()["permit"]},
    )
    assert (pruned.status_code, pruned.json().get("changed")) == (200, True), pruned.text
