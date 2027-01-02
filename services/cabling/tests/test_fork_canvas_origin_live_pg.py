"""Of two Commits made from one version exactly one is stored, whatever moment they come in
(issue #2387, TOPO-ORDER-4).

`test_fork_canvas_origin.py` says on SQLite, which has no row lock, which save is refused.
Here the real routes run on Postgres, each request on a connection of its own:

- two saves from one version let go at once;
- a save queued on the row lock of another one that is not committed yet, which is then
  committed or given up;
- a save that chose its paths, and then another one is stored before it has the row lock;
- the device release of an edit, an own earlier try, and a draft, each beside a save;
- what migration 0021 writes for the drafts that are there.

Env contract: `HERD_TEST_PG_DSN` and `HERD_TEST_PG_REQUIRED` (herd_common.pg_live_suite).
Each test works in a scratch schema of its own, dropped after it, so no sweep of a running
stack sees its forks.
"""

from __future__ import annotations

import asyncio
import importlib.util
import random
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkVersion, ReservationFork
from app.routes import forks
from app.services import version_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

APPLICATION = "fork-canvas-origin-live"
TOKEN = "fork-canvas-origin-live-token"
HEADERS = {"X-Internal-Token": TOKEN}
ROUNDS = 25
WAIT_SECONDS = 20
PORTS = {"ab": ("to-b", "to-a"), "ac": ("to-c", "to-a"), "bc": ("to-c", "to-b")}


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def engine():
    async with scratch_schema(PG_DSN, Base.metadata, "canvas_origin") as schema:
        engine = create_async_engine(
            PG_DSN,
            pool_size=10,
            connect_args={
                "server_settings": {
                    "search_path": schema,
                    "application_name": APPLICATION,
                    "lock_timeout": f"{WAIT_SECONDS}s",
                }
            },
        )
        try:
            await assert_connected_schema(engine, schema)
            yield engine
        finally:
            await engine.dispose()


@pytest.fixture
def sessions(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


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
    """An ACTIVE fork of three devices, with a cable for each line. Version 2 wires ab."""

    async def make(self, client, sessions):
        self.client = client
        self.device = {name: uuid.uuid4() for name in "abc"}
        async with sessions() as db:
            for line, (port_a, port_b) in PORTS.items():
                db.add(
                    Connection(
                        device_a_id=self.device[line[0]],
                        port_a=port_a,
                        device_b_id=self.device[line[1]],
                        port_b=port_b,
                        created_by="t",
                    )
                )
            await db.commit()
        self.rid = uuid.uuid4()
        made = await client.post(
            "/internal/forks",
            json={"reservation_id": str(self.rid), "member_device_ids": self.members},
        )
        assert made.status_code == 201, made.text
        self.id = uuid.UUID(made.json()["fork_id"])
        assert (await self.save("ab", made_from=1)).status_code == 200
        return self

    @property
    def members(self) -> list[str]:
        return [str(d) for d in self.device.values()]

    def canvas(self, *lines, without="") -> dict:
        return {
            "nodes": [
                {"id": name, "data": {"device": {"id": str(id_)}}}
                for name, id_ in self.device.items()
                if name not in without
            ],
            "edges": [
                {
                    "id": line,
                    "source": line[0],
                    "target": line[1],
                    "data": dict(zip(("source_port_name", "target_port_name"), PORTS[line])),
                }
                for line in lines
            ],
        }

    def _body(self, lines, made_from, canvas_id, without="") -> dict:
        origin = {"version": made_from, **({"canvas_id": str(canvas_id)} if canvas_id else {})}
        return {"canvas_data": self.canvas(*lines, without=without), "made_from": origin}

    async def save(self, *lines, made_from=2, canvas_id=None, without=""):
        members = [str(d) for name, d in self.device.items() if name not in without]
        body = self._body(lines, made_from, canvas_id, without)
        path = f"/internal/forks/{self.rid}/save"
        return await self.client.post(path, json={**body, "member_device_ids": members})

    async def draft(self, *lines, made_from=2, canvas_id=None):
        path = f"/internal/forks/{self.rid}/canvas"
        return await self.client.put(path, json=self._body(lines, made_from, canvas_id))

    async def prune(self, name):
        path = f"/internal/forks/{self.rid}/prune-devices"
        return await self.client.post(path, json={"device_ids": [str(self.device[name])]})

    async def read(self) -> dict:
        resp = await self.client.get(f"/internal/forks/{self.rid}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def wired(self) -> set[str]:
        names = {str(id_): name for name, id_ in self.device.items()}
        ends = [(c["device_a_id"], c["device_b_id"]) for c in (await self.read())["connections"]]
        return {"".join(sorted((names[a], names[b]))) for a, b in ends}


@pytest.fixture
async def fork(client, sessions):
    return await Fork().make(client, sessions)


def _is_stale(resp) -> bool:
    detail = resp.json().get("detail")
    return (
        resp.status_code == 409
        and isinstance(detail, dict)
        and detail["error"] == "fork_version_changed"
    )


class Gate:
    """A place in the code where one call stops until it is let go."""

    def __init__(self) -> None:
        self.reached, self.open = asyncio.Event(), asyncio.Event()

    async def stop_here(self) -> None:
        self.reached.set()
        await asyncio.wait_for(self.open.wait(), WAIT_SECONDS)

    async def is_reached(self) -> None:
        await asyncio.wait_for(self.reached.wait(), WAIT_SECONDS)


async def _one_waits_on_a_lock(sessions) -> None:
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"
        " AND wait_event_type = 'Lock' AND datname = current_database()"
    )
    async with sessions() as db:
        while not await db.scalar(query, {"name": APPLICATION}):
            assert asyncio.get_running_loop().time() < deadline, "nothing waits on a lock"
            await db.rollback()
            await asyncio.sleep(0.02)


async def test_of_two_commits_at_once_exactly_one_is_stored(client, sessions):
    """Each adds a line of its own to version 2, in either order of sending. The stored one
    stays whole, and the other is told the line it would release."""
    order = random.Random(2387)
    fork = await Fork().make(client, sessions)
    version, first_sent_won = 2, 0
    for turn in range(ROUNDS):
        lines = [("ab", "ac"), ("ab", "bc")]
        order.shuffle(lines)

        async def send(mine, delay):
            await asyncio.sleep(delay)
            return await fork.save(*mine, made_from=version)

        answers = await asyncio.gather(
            *(send(mine, order.choice((0, 0, 0.002, 0.004))) for mine in lines)
        )
        taken = [i for i, answer in enumerate(answers) if answer.status_code == 200]
        assert len(taken) == 1, (turn, [a.text for a in answers])
        (won,) = taken
        refused = answers[1 - won]
        assert _is_stale(refused), (turn, refused.text)
        assert refused.json()["detail"]["current_version"] == version + 1
        assert len(refused.json()["detail"]["released_lines"]) == 1
        assert await fork.wired() == set(lines[won]), turn
        read = await fork.read()
        assert (read["versions"][0]["version_number"], read["draft_from_version"]) == (
            version + 1,
            version + 1,
        )
        first_sent_won += won == 0
        back = await fork.save("ab", made_from=version + 1)
        version = back.json()["version_number"]
    assert 0 < first_sent_won < ROUNDS, "one of the two always won"


@pytest.mark.parametrize("first_ends", ["committed", "given up"])
async def test_a_commit_queued_behind_another_is_judged_once_it_ended(
    fork, sessions, monkeypatch, first_ends
):
    gate, real = Gate(), version_service.commit_in_time

    async def held(db, fork_id, apply_by):
        if not gate.reached.is_set():
            await db.flush()
            await gate.stop_here()
            if first_ends == "given up":
                raise RuntimeError("the service stopped here")
        await real(db, fork_id, apply_by)

    monkeypatch.setattr(version_service, "commit_in_time", held)
    first = asyncio.create_task(fork.save("ab", "ac"))
    await gate.is_reached()
    second = asyncio.create_task(fork.save("ab", "bc"))
    await _one_waits_on_a_lock(sessions)
    gate.open.set()
    first, second = await asyncio.gather(first, second)
    if first_ends == "committed":
        assert first.status_code == 200, first.text
        assert _is_stale(second), second.text
        assert await fork.wired() == {"ab", "ac"}
    else:
        assert first.status_code == 500
        assert second.status_code == 200, second.text
        assert await fork.wired() == {"ab", "bc"}


@pytest.fixture
def after_path_choice(fork, monkeypatch):
    """Stops the next save between its path choice and the fork's row lock."""
    return _stop_after_path_choice(monkeypatch)


def _stop_after_path_choice(monkeypatch) -> Gate:
    gate, real = Gate(), forks.resolve_canvas_wiring

    async def held(*args, **kwargs):
        resolved = await real(*args, **kwargs)
        if not gate.reached.is_set():
            await gate.stop_here()
        return resolved

    monkeypatch.setattr(forks, "resolve_canvas_wiring", held)
    return gate


@pytest.mark.parametrize("names_a_version", [True, False])
async def test_a_version_stored_before_the_row_lock_refuses_the_save(
    fork, after_path_choice, names_a_version
):
    """Path choice would start again for the changed wiring, and then release it. A caller
    that names no version still gets that."""
    if names_a_version:
        late = asyncio.create_task(fork.save("ab"))
    else:
        body = {"canvas_data": fork.canvas("ab"), "member_device_ids": fork.members}
        late = asyncio.create_task(fork.client.post(f"/internal/forks/{fork.rid}/save", json=body))
    await after_path_choice.is_reached()
    assert (await fork.save("ab", "ac")).status_code == 200
    after_path_choice.open.set()
    answer = await late
    assert _is_stale(answer) is names_a_version, answer.text
    assert await fork.wired() == ({"ab", "ac"} if names_a_version else {"ab"})


async def test_the_release_of_a_device_beside_a_commit_refuses_nothing(fork, monkeypatch):
    assert (await fork.save("ab", "bc")).status_code == 200
    after_path_choice = _stop_after_path_choice(monkeypatch)
    late = asyncio.create_task(fork.save("ab", made_from=3, without="c"))
    await after_path_choice.is_reached()
    assert (await fork.prune("c")).json()["version_number"] == 4
    after_path_choice.open.set()
    answer = await late
    assert answer.status_code == 200, answer.text
    assert await fork.wired() == {"ab"}


async def test_an_own_first_try_stored_late_does_not_refuse_the_second(fork, after_path_choice):
    """The page gave the first one up and sent an edited canvas, which still names the
    version the first was made from."""
    page = uuid.uuid4()
    second = asyncio.create_task(fork.save("ab", "bc", canvas_id=page))
    await after_path_choice.is_reached()
    assert (await fork.save("ab", "ac", canvas_id=page)).status_code == 200
    after_path_choice.open.set()
    answer = await second
    assert answer.status_code == 200, answer.text
    assert await fork.wired() == {"ab", "bc"}


async def test_the_draft_always_says_what_it_was_made_from(client, sessions):
    """A Commit of one page beside a draft of another, made from the version before: the
    draft that is stored, whichever it is, carries its own version."""
    fork = await Fork().make(client, sessions)
    version = 2
    for turn in range(ROUNDS):
        saved, drafted = await asyncio.gather(
            fork.save("ab", "ac", made_from=version), fork.draft("bc", made_from=version)
        )
        assert (saved.status_code, drafted.status_code) == (200, 200), turn
        read = await fork.read()
        is_the_draft = [edge["id"] for edge in read["canvas_data"]["edges"]] == ["bc"]
        assert read["draft_from_version"] == (version if is_the_draft else version + 1), turn
        back = await fork.save("ab", made_from=version + 1)
        version = back.json()["version_number"]


def _migration():
    path = Path(__file__).resolve().parent.parent / "migrations/versions/0021_fork_canvas_origin.py"
    spec = importlib.util.spec_from_file_location("fork_canvas_origin_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._schema, module._PREFIX = None, ""
    return module


def _run(connection, step) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        step()


async def test_the_migration_says_what_each_draft_was_made_from(engine, sessions):
    one, two, three = ({"nodes": [], "edges": [], "n": n} for n in (1, 2, 3))
    drafts = {
        "a Commit's own canvas": (three, "ACTIVE", 3),
        "a copy of an older version": (one, "ACTIVE", 1),
        "one that names its version": ({**two, "draftOfVersion": 2}, "ACTIVE", 2),
        "one that names none": ({"n": 9, "draftOfVersion": 0}, "ACTIVE", 1),
        "one that names no number": ({"n": 9, "draftOfVersion": "two"}, "ACTIVE", 1),
        "one that names a number too long": ({"n": 9, "draftOfVersion": 10**12}, "ACTIVE", 1),
        "an edited one of an older release": ({"n": 9}, "ACTIVE", 1),
        "one that holds a NUL": ({**two, "note": "\0", "draftOfVersion": 2}, "ACTIVE", 2),
        "no object": ([1], "ACTIVE", 1),
        "no object, with the name in it": (["draftOfVersion"], "ACTIVE", 1),
        "none": (None, "ACTIVE", 1),
        "an archived one": (three, "ARCHIVED", 1),
        "an archived one that names its version": (
            {**two, "draftOfVersion": 2},
            "ARCHIVED",
            1,
        ),
    }
    module = _migration()
    module._BATCH = 2  # So that the drafts that name a version take more than one.
    ids = {name: uuid.uuid4() for name in drafts}
    async with sessions() as db:
        for name, (draft, status, _from) in drafts.items():
            db.add(
                ReservationFork(
                    id=ids[name], reservation_id=uuid.uuid4(), canvas_data=draft, status=status
                )
            )
            await db.flush()
            for number, canvas in enumerate((one, two, three), start=1):
                db.add(ForkVersion(fork_id=ids[name], version_number=number, canvas_data=canvas))
        await db.commit()
    async with engine.begin() as connection:
        await connection.run_sync(_run, module.downgrade)
        await connection.run_sync(_run, module.upgrade)
    async with sessions() as db:
        rows = dict(
            (await db.execute(select(ReservationFork.id, ReservationFork.draft_from_version))).all()
        )
        canvases = (await db.scalars(select(ForkVersion.canvas_id))).all()
    assert {name: rows[ids[name]] for name in drafts} == {
        name: expected for name, (_draft, _status, expected) in drafts.items()
    }
    assert set(canvases) == {None}
