"""The internal validate says which stored state of the topology it judged (TOPO-VAL-16,
issue #2427): its name, its revision, and the version that holds the canvas, read by the one
statement that reads the canvas."""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.models.topology import Topology, TopologyVersion
from app.schemas.topology import StoredTopologyValidationResponse, TopologyValidationResponse
from app.services import topology_validation
from app.services.version_service import commit_topology_save
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

OWNER = str(uuid.uuid4())
TOKEN = "token-2427"

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client(monkeypatch):
    async def _get_db():
        async with Session() as session:
            yield session

    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": OWNER,
        "username": "owner",
        "role": "admin",
    }
    with patch("app.routes.versions.find_blocking_reservations", AsyncMock(return_value=[])):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as made:
            yield made
    app.dependency_overrides.clear()


def _canvas(*device_ids: str) -> dict:
    return {
        "nodes": [{"id": f"n-{d}", "data": {"device": {"id": d}}} for d in device_ids],
        "edges": [],
    }


async def _judge(client, topology_id: str, **params) -> dict:
    resp = await client.post(
        f"/topologies/{topology_id}/validate/internal",
        headers={"X-Internal-Token": TOKEN},
        params=params,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _versions(topology_id: str) -> dict[int, str]:
    async with Session() as db:
        rows = await db.execute(
            select(TopologyVersion.version_number, TopologyVersion.id).where(
                TopologyVersion.topology_id == uuid.UUID(topology_id)
            )
        )
        return {number: str(version_id) for number, version_id in rows}


async def test_it_names_the_state_each_kind_of_write_leaves(client):
    """Every write moves the revision; the version moves only when the canvas was written."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    path = f"/topologies/{(await client.post('/topologies', json={'name': 'Lab'})).json()['id']}"
    topology_id = path.rsplit("/", 1)[1]
    seen = [await _judge(client, topology_id)]

    async def save(revision, **body):
        resp = await client.put(path, json={**body, "expected_revision": revision})
        assert resp.status_code == 200, resp.text
        seen.append(await _judge(client, topology_id))

    await save(0, canvas_data=_canvas(a))
    await save(1, canvas_data=_canvas(a, b))
    await save(2, name="Renamed")
    versions = await _versions(topology_id)
    restored = await client.post(f"{path}/versions/{versions[1]}/restore", json={})
    assert restored.status_code == 200, restored.text
    seen.append(await _judge(client, topology_id))

    versions = await _versions(topology_id)
    assert sorted(versions) == [1, 2, 3]
    states = [(s["revision"], s["version_id"], s["name"], s["device_ids"]) for s in seen]
    assert states[:4] == [
        (0, None, "Lab", []),
        (1, versions[1], "Lab", [a]),
        (2, versions[2], "Lab", sorted([a, b])),
        (3, versions[2], "Renamed", sorted([a, b])),
    ]
    assert (states[4][0], states[4][1], states[4][3]) == (4, versions[3], [a])
    read = (await client.get(path)).json()
    assert read["revision"] == states[4][0]


async def test_the_newest_version_is_the_topologys_own(client):
    """Another topology with more versions does not lend it one."""
    ids = []
    for saves in (1, 3):
        made = (await client.post("/topologies", json={"name": f"{saves} saves"})).json()["id"]
        for revision in range(saves):
            body = {"canvas_data": _canvas(str(uuid.uuid4())), "expected_revision": revision}
            assert (await client.put(f"/topologies/{made}", json=body)).status_code == 200
        ids.append(made)
    for topology_id, saves in zip(ids, (1, 3)):
        judged = await _judge(client, topology_id)
        assert judged["version_id"] == (await _versions(topology_id))[saves]


@pytest.mark.parametrize("other_writer", [False, True], ids=["the same person", "another"])
async def test_a_save_under_a_restore_leaves_the_newest_version_the_stored_canvas(
    client, other_writer
):
    """A restore of the canvas it read as stored, while a save stores another one: what is
    stored after it and the version the judgment names hold one canvas."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    path = f"/topologies/{(await client.post('/topologies', json={'name': 'Lab'})).json()['id']}"
    topology_id = path.rsplit("/", 1)[1]
    first = {"canvas_data": _canvas(a), "expected_revision": 0}
    assert (await client.put(path, json=first)).status_code == 200
    version = (await _versions(topology_id))[1]

    async def a_save_lands(_topology_id):
        async with Session() as db:
            await commit_topology_save(
                db,
                uuid.UUID(topology_id),
                {
                    "canvas_data": _canvas(a, b),
                    "modified_by": uuid.uuid4() if other_writer else uuid.UUID(OWNER),
                },
                expected_revision=1,
                snapshot=TopologyVersion(
                    topology_id=uuid.UUID(topology_id),
                    canvas_data=_canvas(a, b),
                    name="Lab",
                    created_by=uuid.UUID(OWNER),
                    author_name="owner",
                ),
            )
        return []

    with patch("app.routes.versions.find_blocking_reservations", a_save_lands):
        restored = await client.post(
            f"{path}/versions/{version}/restore", json={}, headers={"Authorization": "Bearer t"}
        )
    assert restored.status_code == 200, restored.text
    judged = await _judge(client, topology_id)
    assert (judged["revision"], judged["device_ids"]) == (3, [a])
    assert judged["version_id"] == (await _versions(topology_id))[3]
    async with Session() as db:
        newest = await db.get(TopologyVersion, uuid.UUID(judged["version_id"]))
        assert newest.canvas_data == _canvas(a)


async def test_a_topology_deleted_under_a_restore_is_a_404(client):
    path = f"/topologies/{(await client.post('/topologies', json={'name': 'Lab'})).json()['id']}"
    topology_id = path.rsplit("/", 1)[1]
    first = {"canvas_data": _canvas(str(uuid.uuid4())), "expected_revision": 0}
    assert (await client.put(path, json=first)).status_code == 200
    version = (await _versions(topology_id))[1]

    async def it_is_deleted(_topology_id):
        async with Session() as db:
            await db.delete(await db.get(Topology, uuid.UUID(topology_id)))
            await db.commit()
        return []

    with patch("app.routes.versions.find_blocking_reservations", it_is_deleted):
        restored = await client.post(
            f"{path}/versions/{version}/restore", json={}, headers={"Authorization": "Bearer t"}
        )
    assert (restored.status_code, restored.json()) == (404, {"detail": "Topology not found"})


async def test_canvas_and_revision_come_from_one_statement(client):
    """Two statements could straddle a save, and answer one state's canvas under the other's
    revision. The race itself is on Postgres (reservations' test_booked_revision_live_pg.py)."""
    topology_id = (await client.post("/topologies", json={"name": "Lab"})).json()["id"]
    statements: list[str] = []

    def note(_conn, _cursor, statement, *_rest):
        if "topolog" in statement:
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        await _judge(client, topology_id)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)
    (only,) = statements
    for column in ("topologies.name", "topologies.canvas_data", "topologies.revision"):
        assert column in only
    assert "FROM topology_versions" in only


async def test_a_save_during_the_judgment_changes_nothing_it_answers(client):
    """The judgment itself takes seconds with a routing pass; what it answers stays what it
    read."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    topology_id = (await client.post("/topologies", json={"name": "Lab"})).json()["id"]
    path = f"/topologies/{topology_id}"
    first = {"canvas_data": _canvas(a), "expected_revision": 0}
    assert (await client.put(path, json=first)).status_code == 200
    real = topology_validation.validate_canvas_edges

    async def saved_meanwhile(canvas, db):
        body = {"canvas_data": _canvas(b), "expected_revision": 1, "name": "After"}
        assert (await client.put(path, json=body)).status_code == 200
        return await real(canvas, db)

    with patch.object(topology_validation, "validate_canvas_edges", saved_meanwhile):
        judged = await _judge(client, topology_id)
    assert (judged["revision"], judged["name"], judged["device_ids"]) == (1, "Lab", [a])
    assert judged["version_id"] == (await _versions(topology_id))[1]
    assert (await _judge(client, topology_id))["revision"] == 2


async def test_the_answer_only_adds_to_what_an_older_reservations_reads(client):
    """During an upgrade a reservations from before reads this answer: every field it knows is
    there, with the type it had. The route a person calls answers those fields alone."""
    topology_id = (await client.post("/topologies", json={"name": "Lab"})).json()["id"]
    known = {"valid": True, "invalid_edges": [], "device_ids": [], "invalid_routes": []}
    judged = await _judge(client, topology_id)
    assert judged == {**known, "name": "Lab", "revision": 0, "version_id": None}
    assert set(TopologyValidationResponse.model_fields) == set(known)
    assert issubclass(StoredTopologyValidationResponse, TopologyValidationResponse)
    public = await client.post(f"/topologies/{topology_id}/validate")
    assert public.json() == known
    assert (await _judge(client, topology_id, l3="0"))["revision"] == 0


async def test_a_topology_that_is_not_stored_is_a_404_reservations_knows_by_its_detail(client):
    """Reservations tells it by these words from a 404 of anything else (RES-TOPO-7)."""
    resp = await client.post(
        f"/topologies/{uuid.uuid4()}/validate/internal", headers={"X-Internal-Token": TOKEN}
    )
    assert (resp.status_code, resp.json()) == (404, {"detail": "Topology not found"})


@pytest.mark.parametrize(("params", "passes"), [({}, 1), ({"l3": "1"}, 1), ({"l3": "0"}, 0)])
async def test_l3_0_skips_the_routing_pass_and_the_placement(client, params, passes):
    canvas = _canvas(str(uuid.uuid4()))
    canvas["nodes"][0]["data"]["l3"] = {"routes": []}
    topology_id = (await client.post("/topologies", json={"name": "Lab"})).json()["id"]
    body = {"canvas_data": canvas, "expected_revision": 0}
    assert (await client.put(f"/topologies/{topology_id}", json=body)).status_code == 200
    placement, routing = "resolve_canvas_wiring", "validate_canvas_l3"
    with (
        patch.object(
            topology_validation, placement, side_effect=getattr(topology_validation, placement)
        ) as placed,
        patch.object(
            topology_validation, routing, side_effect=getattr(topology_validation, routing)
        ) as routed,
    ):
        judged = await _judge(client, topology_id, **params)
    assert (placed.await_count, routed.await_count, judged["valid"]) == (passes, passes, True)
