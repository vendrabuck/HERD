"""Postgres-live proof that two dry runs of a topology import never refuse each other's
rows (issue #2600, TOPO-BULK-27). A dry run holds every topology it changed until it ends,
so two at once that changed the same ones in other orders used to wait on each other until
PostgreSQL refused a row of one.

Through the real route, each request's session on its own connection: JSON and CSV, in one
process, whose queue orders the dry runs, and as if each were in a process of its own;
beside a commit; after a dry run that lost its connection half way, which goes on in a new
rehearsal; and with a turn that does not come and a client that leaves.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test runs in a scratch schema of its own (issue #2245).
"""

from __future__ import annotations

import asyncio
import csv
import io
import json

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.services import bulk_service
from herd_common import rehearsal
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _topology_round_trip as lab

_PG = pg_live_target()
PG_DSN = _PG.dsn

ROUNDS = 4
TOPOLOGIES = [f"lab {n}" for n in range(8)]
KEY = rehearsal.turn_key(bulk_service.REHEARSAL_TURN)

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "topology_turns") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    await assert_connected_schema(engine, schema)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await lab.cable_every_pair(factory)
    yield factory
    await engine.dispose()


@pytest.fixture(params=["one process", "a process each"])
def processes(request, monkeypatch):
    """With "a process each", no two requests share a queue, as in two replicas."""
    if request.param == "a process each":
        monkeypatch.setattr(rehearsal, "_queue", lambda turn: asyncio.Lock())


@pytest.fixture
async def client(sessions):
    async def pg_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: lab.ADMIN
    transport = httpx.ASGITransport(app=app)
    with lab.lab_services():
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


def _file(fmt: str, rows) -> bytes:
    """A file that cables each (name, id) of `rows` from `led` to `sw-a`, where the stored
    topology has `sw-a` and `sw-b`. A row without an id creates a topology."""
    if fmt == "json":
        canvas = lab.pair_canvas("led", "sw-a")
        items = [{"id": row_id, "name": name, "canvas": canvas} for name, row_id in rows]
        return json.dumps(items).encode()
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=bulk_service.TOPOLOGY_CSV_COLUMNS)
    writer.writeheader()
    for name, row_id in rows:
        line = {"source_device": "led", "source_port": "p", "target_device": "sw-a"}
        line |= {"target_port": "p", "layer": "L1", "topology_name": name}
        writer.writerow({**line, "topology_id": row_id or ""})
    return out.getvalue().encode()


async def _stored(sessions) -> list[tuple[str, str]]:
    """The stored topologies: two share a name, which a CSV commits together."""
    canvas = lab.pair_canvas("sw-a", "sw-b")
    names = [*TOPOLOGIES, TOPOLOGIES[0]]
    return [(name, await lab.store(sessions, name, lab.ONE, canvas)) for name in names]


@pytest.mark.parametrize("order", [1, -1], ids=["in one order", "in opposite orders"])
@pytest.mark.parametrize("formats", [("json", "json"), ("csv", "csv"), ("json", "csv")])
async def test_two_dry_runs_at_once_each_say_what_they_say_alone(
    client, sessions, processes, formats, order
):
    rows = [*await _stored(sessions), *((f"new {n}", None) for n in range(3))]
    before = await lab.stored(sessions)
    calls = [(_file(formats[0], rows), formats[0]), (_file(formats[1], rows[::order]), formats[1])]
    alone = [await lab.import_file(client, *call, True) for call in calls]
    for report in alone:
        assert sorted(row["action"] for row in report) == ["create"] * 3 + ["update"] * 9
    for _ in range(ROUNDS):
        assert alone == await asyncio.gather(
            *(lab.import_file(client, *call, True) for call in calls)
        )
    assert await lab.stored(sessions) == before


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_commit_beside_a_dry_run_gets_what_it_gets_alone(client, sessions, fmt):
    """A topology name is not unique, so a row of either waits for the other only where
    both change one topology."""
    for n in range(ROUNDS):
        rows = (await _stored(sessions))[:-1]
        rows = [(name, row_id) for name, row_id in rows]
        requests = [
            lab.import_file(client, _file(fmt, rows[:: -1 if n % 2 else 1]), fmt, True),
            lab.import_file(client, _file(fmt, rows), fmt, False),
        ]
        reports = await asyncio.wait_for(asyncio.gather(*requests), 60)
        for report in reports:
            assert [(row["action"], row["reason"]) for row in report] == [("update", None)] * 8
        stored = await lab.stored(sessions)
        assert all(len(stored[row_id]["versions"]) == 2 for _, row_id in rows)
        async with sessions() as db:
            await db.execute(text("DELETE FROM topology_versions"))
            await db.execute(text("DELETE FROM topologies"))
            await db.commit()


@pytest.mark.parametrize("dry_run", [True, False], ids=["a dry run", "another commit"])
async def test_topologies_of_one_name_are_locked_in_one_order(client, sessions, dry_run):
    """A CSV import commits the topologies of one name together, so it holds the first
    while it changes the next. Each file names them in the other's order, and one writes
    half of the ids in upper case."""
    for _ in range(ROUNDS):
        canvas = lab.pair_canvas("sw-a", "sw-b")
        rows = [("twins", await lab.store(sessions, "twins", lab.ONE, canvas)) for _ in range(12)]
        other = [(name, i.upper() if n % 2 else i) for n, (name, i) in enumerate(rows[::-1])]
        reports = await asyncio.wait_for(
            asyncio.gather(
                lab.import_file(client, _file("csv", rows), "csv", False),
                lab.import_file(client, _file("csv", other), "csv", dry_run),
            ),
            60,
        )
        for report in reports:
            assert [(row["action"], row["reason"]) for row in report] == [("update", None)] * 12


async def _waiting_for_the_turn(sessions, schema: str) -> int:
    async with sessions() as db:
        return await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :schema "
                "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
            ),
            {"schema": schema},
        )


async def test_a_dry_run_that_lost_its_connection_takes_a_new_turn(client, sessions, monkeypatch):
    """Its second rehearsal is one like any other: it holds the turn while it runs."""
    rows = [*await _stored(sessions)]
    before = await lab.stored(sessions)
    held, real = [], bulk_service._import_topology_rows

    async def watched(db, indices, *args):
        pid = await db.scalar(text("SELECT pg_backend_pid()"))
        async with sessions() as other:
            held.append(
                await other.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                        "AND pid = :pid AND objid::bigint = :low AND classid::bigint = :high"
                    ),
                    {"pid": pid, "low": KEY & 0xFFFFFFFF, "high": KEY >> 32},
                )
            )
            if len(held) == 2:
                await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        return await real(db, indices, *args)

    monkeypatch.setattr(bulk_service, "_import_topology_rows", watched)
    report = await asyncio.wait_for(
        lab.import_file(client, _file("csv", rows[:-1]), "csv", True), 30
    )
    assert [row["action"] for row in report].count("reject") == 1
    assert held == [1] * 8
    assert await lab.stored(sessions) == before


async def test_a_turn_that_does_not_come_and_a_client_that_leaves(
    client, sessions, schema, monkeypatch
):
    content = _file("json", await _stored(sessions))
    request = client.build_request(
        "POST", "/topologies/import", params={"dry_run": True}, files={"file": ("x.json", content)}
    )
    async with sessions() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": KEY})
        left = asyncio.create_task(_client_leaves(request, sessions, schema))
        assert await asyncio.wait_for(left, 20) == rehearsal.CLIENT_LEFT_STATUS
        assert await _waiting_for_the_turn(sessions, schema) == 0
        monkeypatch.setattr(rehearsal, "REHEARSAL_TURN_SECONDS", 0.2)
        answer = await client.send(request)
        assert answer.status_code == 409
        assert answer.json() == {"detail": rehearsal.TURN_NOT_REACHED_DETAIL}
    assert (await client.send(request)).status_code == 200


async def _client_leaves(request: httpx.Request, sessions, schema: str) -> int:
    """The status of a request whose client leaves once it waits for its turn."""
    body = [{"type": "http.request", "body": request.read(), "more_body": False}]
    statuses = []

    async def receive():
        if body:
            return body.pop()
        while not await _waiting_for_the_turn(sessions, schema):
            await asyncio.sleep(0.01)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": request.url.path,
        "raw_path": request.url.raw_path,
        "query_string": request.url.query,
        "root_path": "",
        "headers": [(key.lower(), value) for key, value in request.headers.raw],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    await app(scope, receive, send)
    return statuses[0]
