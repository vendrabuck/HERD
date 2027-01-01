"""Postgres-live proof that rehearsals of imports never refuse each other's rows (issue
#2600, INV-BULK-18, INV-BULK-33). A rehearsal holds every name and row it wrote until it
ends, so two at once used to wait on each other until PostgreSQL refused a row of one.

Through the real routes, each request's session on its own connection, with the requests
in one process, whose queue orders them, and as if each were in a process of its own,
where only the advisory lock does:

- every pair of the rehearsing routes on the same names, in one order, in opposite orders,
  in part, and beside names apart by case: each report is the one the rehearsal gives
  alone, which is the one of a commit; and twelve of every kind at once;
- beside a committing import of the same names, started before it, after it, and with it:
  the commit gets what it gets alone;
- what a wait costs the others: no connection of the pool but one;
- a turn that does not come in time, and a client that leaves, waiting or at work.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test runs in a scratch schema of its own (issue #2245).
"""

from __future__ import annotations

import asyncio
import itertools
import json

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.services import bulk_service
from app.services.live_ledger import ROW_BUSY_DETAIL
from herd_common import rehearsal
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._rehearsal_sets import SECTIONS, seeded, tables

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a010", "role": "admin", "username": "pg"}
# Rounds of each race, few enough for the gate.
ROUNDS = 2
COMMIT_ROUNDS = 6
NOT_REACHED = {"detail": rehearsal.TURN_NOT_REACHED_DETAIL}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "turns") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    await assert_connected_schema(engine, schema)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await seeded(factory)
    yield factory
    await engine.dispose()


@pytest.fixture(params=["one process", "a process each"])
def processes(request, monkeypatch):
    """With "a process each", no two requests share a queue, as in two replicas."""
    if request.param == "a process each":
        monkeypatch.setattr(rehearsal, "_queue", lambda turn: asyncio.Lock())
    return request.param


@pytest.fixture
async def client(sessions):
    async def pg_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# The rehearsals ------------------------------------------------------------------------


def _templates(names) -> list[dict]:
    row = {"driver_name": "Drv", "vendor": "V", "model": "M", "sections": SECTIONS}
    return [{"name": f"T {name}", **row} for name in names]


def _devices(names, *, on_their_own_template: bool = False) -> list[dict]:
    return [
        {
            "name": f"D {name}",
            "template_name": f"T {name}" if on_their_own_template else "Stored",
            "topology_type": "PHYSICAL",
            "field_data": {"ip": "192.0.2.1"},
        }
        for name in names
    ]


# What each rehearsal of some names sends: its path, its query, and its document.
REHEARSALS = {
    "devices": lambda names: ("/devices/import", {"dry_run": True}, _devices(names)),
    "new devices": lambda names: (
        "/devices/import",
        {"dry_run": True, "create_only": True},
        _devices(names),
    ),
    "templates": lambda names: ("/templates/import", {"dry_run": True}, _templates(names)),
    "new templates": lambda names: (
        "/templates/import",
        {"dry_run": True, "create_only": True},
        _templates(names),
    ),
    "both": lambda names: (
        "/import/rehearsal",
        {},
        {"templates": _templates(names), "devices": _devices(names, on_their_own_template=True)},
    ),
}


def _request(client, path: str, params: dict, document) -> httpx.Request:
    files = {"file": ("f.json", json.dumps(document).encode(), "application/json")}
    return client.build_request("POST", path, params=params, files=files)


async def _sent(client, path: str, params: dict, document) -> dict:
    resp = await client.send(_request(client, path, params, document))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _rehearse(client, kind: str, names) -> list[dict]:
    """The reports of one rehearsal: two for the one of both lists."""
    answer = await _sent(client, *REHEARSALS[kind](names))
    return [answer["templates"], answer["devices"]] if kind == "both" else [answer]


_NEW = [f"new {n}" for n in range(8)]
_HELD = ["held 0", "held 1", "held 2"]  # stored before the races, as templates and devices
_NAMES = [*_NEW[:4], *_HELD, *_NEW[4:]]
SHAPES = {
    "in one order": (_NAMES, _NAMES),
    "in opposite orders": (_NAMES, _NAMES[::-1]),
    "overlapping in part": (_NAMES[:8], [*_NAMES[:2:-1], "x", "y"]),
    "apart by case and by an outer space": (
        [*_NAMES, *(name.upper() for name in _NAMES)],
        [*(name.upper() for name in _NAMES[::-1]), *(f"{name} " for name in _NAMES)],
    ),
}


async def _store_the_held(client) -> None:
    for resource, rows in (
        ("templates", _templates(_HELD)),
        ("devices", _devices(_HELD, on_their_own_template=True)),
    ):
        assert (await _sent(client, f"/{resource}/import", {}, rows))["created"] == len(rows)


@pytest.mark.parametrize(
    "kinds", list(itertools.combinations_with_replacement(REHEARSALS, 2)), ids=" and ".join
)
async def test_two_at_once_each_say_what_they_say_alone(client, sessions, processes, kinds):
    await _store_the_held(client)
    before = await tables(sessions)
    for shape, names in SHAPES.items():
        calls = list(zip(kinds, names, strict=True))
        alone = [await _rehearse(client, *call) for call in calls]
        for _ in range(ROUNDS):
            both = await asyncio.gather(*(_rehearse(client, *call) for call in calls))
            assert both == alone, shape
    assert await tables(sessions) == before


async def test_twelve_at_once_each_say_what_they_say_alone(client, sessions, processes):
    await _store_the_held(client)
    before = await tables(sessions)
    calls = []
    for n, kind in zip(range(12), itertools.cycle(REHEARSALS)):
        names = _NAMES[n:] + _NAMES[:n]
        calls.append((kind, names[::-1] if n % 2 else names))
    alone = [await _rehearse(client, *call) for call in calls]
    for _ in range(ROUNDS):
        at_once = await asyncio.gather(*(_rehearse(client, *call) for call in calls))
        assert at_once == alone
    assert await tables(sessions) == before


async def _waits_for(sessions, schema: str, what: str) -> int:
    """How many requests wait for a lock: `advisory` (the turn), `relation`, or
    `transactionid` (a name or row another transaction wrote)."""
    async with sessions() as db:
        return await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :schema "
                "AND wait_event_type = 'Lock' AND wait_event = :what"
            ),
            {"schema": schema, "what": what},
        )


async def _until(condition) -> None:
    async with asyncio.timeout(20):
        while not await condition():
            await asyncio.sleep(0.005)


# Beside a committing import -------------------------------------------------------------


async def _commit(client, kind: str, names, create_only: bool) -> list[dict]:
    """The imports that write what the rehearsal of this kind rehearses."""
    params, own = {"create_only": create_only}, kind == "both"
    reports = []
    if own or "templates" in kind:
        reports.append(await _sent(client, "/templates/import", params, _templates(names)))
    if own or "devices" in kind:
        rows = _devices(names, on_their_own_template=own)
        reports.append(await _sent(client, "/devices/import", params, rows))
    return reports


@pytest.mark.parametrize("first", ["the rehearsal", "the commit", "neither"])
@pytest.mark.parametrize("create_only", [False, True])
@pytest.mark.parametrize("kind", REHEARSALS)
async def test_a_commit_beside_a_rehearsal_gets_what_it_gets_alone(
    client, sessions, kind, create_only, first
):
    """Each row of the rehearsal says what the data was when it was judged: the name is
    free, or the commit has it."""
    for n in range(COMMIT_ROUNDS):
        names = [f"{n} {name}" for name in _NEW]
        pair = [
            _rehearse(client, kind, names[::-1] if n % 2 else names),
            _commit(client, kind, names, create_only),
        ]
        order = [1, 0] if first == "the commit" else [0, 1]
        tasks = {}
        for which in order:
            tasks[which] = asyncio.create_task(pair[which])
            if first != "neither":
                await asyncio.sleep(0.01 * (n % 3))
        rehearsed = await asyncio.wait_for(tasks[0], 60)
        for report in await asyncio.wait_for(tasks[1], 60):
            assert [row["action"] for row in report["rows"]] == ["create"] * len(names)
        for report in rehearsed:
            for row in report["rows"]:
                taken = f"{'Template' if row['identity'][0] == 'T' else 'Device'} with name "
                refused = f"its template 'T {row['identity'][2:]}' was refused in the same file"
                assert row["reason"] in (None, f"{taken}'{row['identity']}' already exists") or (
                    kind == "both" and row["reason"] == refused
                ), row


async def test_the_one_second_of_a_dynamic_templates_write_is_kept(client, sessions, monkeypatch):
    """A write that changes a dynamic template's fields waits at most one second for its
    row (INV-TPL-33), also when a rehearsal holds it: the import's row is refused in
    words, and the same import is taken once the rehearsal has ended."""
    change = {"name": "Dyn", "driver_name": "Recipe", "hypervisor_name": "hv"}
    change |= {"sections": SECTIONS, "vendor": "New"}
    path, real = "/templates/import", bulk_service._import_template_row
    at_the_second_row, go_on = asyncio.Event(), asyncio.Event()

    async def watched(db, index, *args):
        if index == 1:
            at_the_second_row.set()
            await go_on.wait()
        return await real(db, index, *args)

    monkeypatch.setattr(bulk_service, "_import_template_row", watched)
    rows = [change, *_templates(["new"])]
    at_work = asyncio.create_task(_sent(client, path, {"dry_run": True}, rows))
    await asyncio.wait_for(at_the_second_row.wait(), 20)
    [refused] = (await asyncio.wait_for(_sent(client, path, {}, [change]), 10))["rows"]
    assert (refused["action"], refused["reason"]) == ("reject", ROW_BUSY_DETAIL)
    go_on.set()
    report = await asyncio.wait_for(at_work, 10)
    assert [row["action"] for row in report["rows"]] == ["update", "create"]
    [taken] = (await _sent(client, path, {}, [change]))["rows"]
    assert (taken["action"], taken["reason"]) == ("update", None)


# What a wait costs, and how it ends -----------------------------------------------------


_KEY = rehearsal.turn_key(bulk_service.REHEARSAL_TURN)


@pytest.fixture
async def held(sessions):
    """The turn, held by another process until the test lets it go."""
    async with sessions() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _KEY})
        yield db


async def test_waiting_rehearsals_hold_one_connection_of_the_pool(client, sessions, schema, held):
    """Thirty wait, twice the pool's fifteen connections, and the service still answers."""
    at_rest = sessions.kw["bind"].pool.checkedout()
    kinds = zip(range(30), itertools.cycle(REHEARSALS))
    waiting = [asyncio.create_task(_rehearse(client, kind, _NEW)) for _, kind in kinds]
    await _until(lambda: _waits_for(sessions, schema, "advisory"))
    for _ in range(20):
        resp = await asyncio.wait_for(client.get("/device-groups"), 5)
        assert resp.status_code == 200
        assert sessions.kw["bind"].pool.checkedout() <= at_rest + 1
    await held.rollback()
    for reports in await asyncio.wait_for(asyncio.gather(*waiting), 60):
        assert {row["action"] for report in reports for row in report["rows"]} == {"create"}


@pytest.mark.parametrize("kind", REHEARSALS)
async def test_a_turn_that_does_not_come_in_time_is_refused_in_words(
    client, sessions, monkeypatch, held, kind
):
    """The first of the queue waits for the other process, the second for the first."""
    monkeypatch.setattr(rehearsal, "REHEARSAL_TURN_SECONDS", 0.3)
    before = await tables(sessions)

    def send():
        return client.send(_request(client, *REHEARSALS[kind](_NEW)))

    answers = await asyncio.wait_for(asyncio.gather(send(), send()), 10)
    assert [(a.status_code, a.json()) for a in answers] == [(409, NOT_REACHED)] * 2
    await held.rollback()
    assert (await send()).status_code == 200
    assert await tables(sessions) == before


class _Leaving:
    """One request sent straight to the app, whose client can leave."""

    def __init__(self, request: httpx.Request):
        self._request = request
        self.leave = asyncio.Event()
        self.status: int | None = None
        self._body_sent = False
        self.task = asyncio.create_task(self._run())

    async def _receive(self):
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": self._request.read(), "more_body": False}
        await self.leave.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]

    async def _run(self):
        url = self._request.url
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": url.path,
            "raw_path": url.raw_path,
            "query_string": url.query,
            "root_path": "",
            "headers": [(k.lower(), v) for k, v in self._request.headers.raw],
            "client": ("test", 1),
            "server": ("test", 80),
        }
        await app(scope, self._receive, self._send)


@pytest.mark.parametrize("kind", REHEARSALS)
async def test_a_client_that_leaves_while_it_waits_gives_up_its_place(
    client, sessions, schema, held, kind
):
    """One leaves at the head of the queue, where it waits in the database, and one
    behind it."""
    head = _Leaving(_request(client, *REHEARSALS[kind](_NEW)))
    await _until(lambda: _waits_for(sessions, schema, "advisory"))
    behind = _Leaving(_request(client, *REHEARSALS[kind](_NEW)))
    await asyncio.sleep(0.05)
    for left in (behind, head):
        left.leave.set()
        await asyncio.wait_for(left.task, 5)
        assert left.status == rehearsal.CLIENT_LEFT_STATUS
    assert await _waits_for(sessions, schema, "advisory") == 0
    await held.rollback()
    await asyncio.wait_for(_rehearse(client, kind, _NEW), 5)


@pytest.mark.parametrize("kind", REHEARSALS)
async def test_a_client_that_leaves_ends_its_rehearsal_and_gives_the_turn_back(
    client, sessions, schema, kind
):
    """The rehearsal is at a row another transaction holds, so it could not end itself."""
    before = await tables(sessions)
    async with sessions() as other:
        table = "devices" if "devices" in kind else "device_templates"
        await other.execute(text(f"LOCK TABLE {table} IN SHARE MODE"))
        at_work = _Leaving(_request(client, *REHEARSALS[kind](_NEW)))
        await _until(lambda: _waits_for(sessions, schema, "relation"))
        next_one = asyncio.create_task(_rehearse(client, kind, _NEW))
        await asyncio.sleep(0.05)
        assert not next_one.done()
        at_work.leave.set()
        await asyncio.wait_for(at_work.task, 5)
        assert at_work.status == rehearsal.CLIENT_LEFT_STATUS
        await other.rollback()
    await asyncio.wait_for(next_one, 5)
    assert await tables(sessions) == before


async def test_a_client_that_leaves_a_commit_does_not_end_it(client, sessions):
    """Only a rehearsal ends with its client: rows a commit has stored stay stored."""
    leaving = _Leaving(_request(client, "/devices/import", {}, _devices(_NEW)))
    leaving.leave.set()
    await asyncio.wait_for(leaving.task, 20)
    assert leaving.status == 200
    stored = {row["name"] for row in (await tables(sessions))["devices"]}
    assert {f"D {name}" for name in _NEW} <= stored
