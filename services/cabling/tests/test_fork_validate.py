"""POST /internal/forks/{reservation_id}/validate (issue #2240, TOPO-FORK-26).

Reservations asks it on a device-set PATCH of an ACTIVE reservation: does the
reservation have a fork, and does a line the fork wires between two devices of the new
set still have a cable path. Each fork here is saved through the real save route, so the
wiring rows are the ones a save writes, and then a cable is taken away.
"""

import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

HDR = {"X-Internal-Token": "test-internal-token"}
A, B, C = (str(uuid.UUID(int=n)) for n in (1, 2, 3))

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", HDR["X-Internal-Token"])
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    async def _get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _cable(a: str, b: str, port: str) -> uuid.UUID:
    async with Session() as db:
        row = Connection(
            device_a_id=uuid.UUID(a),
            port_a=port,
            device_b_id=uuid.UUID(b),
            port_b=port,
            connection_type="L1",
            created_by="t",
        )
        db.add(row)
        await db.commit()
        return row.id


async def _pull(cable_id: uuid.UUID) -> None:
    async with Session() as db:
        await db.execute(delete(Connection).where(Connection.id == cable_id))
        await db.commit()


def _canvas(devices: list[str], lines: list[tuple]) -> dict:
    """Lines are (edge id, device, device) or (edge id, device, device, port)."""
    return {
        "nodes": [{"id": f"n-{d}", "data": {"device": {"id": d}}} for d in devices],
        "edges": [
            {
                "id": edge_id,
                "source": f"n-{a}",
                "target": f"n-{b}",
                "data": {
                    "layer": "L1",
                    **({"source_port_name": port[0], "target_port_name": port[0]} if port else {}),
                },
            }
            for edge_id, a, b, *port in lines
        ],
    }


async def _saved_fork(client, canvas: dict) -> uuid.UUID:
    """A fork created empty and saved once with `canvas`, for A, B, and C."""
    rid = uuid.uuid4()
    members = {"member_device_ids": [A, B, C]}
    created = await client.post(
        "/internal/forks", json={"reservation_id": str(rid), **members}, headers=HDR
    )
    assert created.status_code == 201, created.text
    await _save(client, rid, canvas)
    return rid


async def _save(client, rid, canvas: dict) -> dict:
    saved = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": [A, B, C]},
        headers=HDR,
    )
    assert saved.status_code == 200, saved.text
    return saved.json()


async def _ask(client, rid, members: list[str], headers=HDR):
    return await client.post(
        f"/internal/forks/{rid}/validate", json={"member_device_ids": members}, headers=headers
    )


@pytest.mark.asyncio
async def test_a_reservation_with_no_fork_is_404(client):
    resp = await _ask(client, uuid.uuid4(), [A])
    assert (resp.status_code, resp.json()) == (404, {"detail": "Fork not found"})


@pytest.mark.asyncio
async def test_the_route_requires_the_internal_token(client):
    resp = await _ask(client, uuid.uuid4(), [A], headers={"X-Internal-Token": "wrong"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_a_wired_line_that_lost_its_cable_is_named(client):
    cable = await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B)]))
    whole = (await _ask(client, rid, [A, B, C])).json()
    assert whole == {"valid": True, "invalid_edges": [], "device_ids": [A, B], "invalid_routes": []}

    await _pull(cable)
    broken = (await _ask(client, rid, [A, B, C])).json()
    assert broken["valid"] is False
    assert [
        (e["edge_id"], e["source_device_id"], e["target_device_id"], e["reason"])
        for e in broken["invalid_edges"]
    ] == [("e1", A, B, "no_path")]


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [B, B.upper().replace("-", "")], ids=["canonical", "other"])
async def test_a_device_outside_the_new_set_and_its_lines_are_left_out(client, spelled):
    """The line to the device being taken off is what lost its cable; the canvas may
    spell the device's id another way."""
    cable = await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, spelled], [("e1", A, spelled)]))
    await _pull(cable)
    body = (await _ask(client, rid, [A, C])).json()
    assert (body["valid"], body["invalid_edges"], body["device_ids"]) == (True, [], [A])


@pytest.mark.asyncio
async def test_a_line_the_save_left_unwired_is_not_judged(client):
    """TOPO-FORK-18: the save accepts a line on chosen ports no cable joins and wires
    nothing for it, so it is no reason to refuse a device afterwards."""
    await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B), ("e2", A, B, "eth9")]))
    async with Session() as db:
        assert (await db.execute(select(ForkConnection.edge_key))).scalars().all() == ["e1"]
    assert (await _ask(client, rid, [A, B, C])).json()["valid"] is True


@pytest.mark.asyncio
async def test_a_line_drawn_again_is_judged_under_its_new_id(client):
    """Issue #2240: the wire kept its cable, and the line is the same one for wiring."""
    cable = await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B)]))
    await _save(client, rid, _canvas([A, B], [("e1-redrawn", A, B)]))
    assert (await _ask(client, rid, [A, B, C])).json()["valid"] is True
    await _pull(cable)
    broken = (await _ask(client, rid, [A, B, C])).json()
    assert [(e["edge_id"], e["reason"]) for e in broken["invalid_edges"]] == [
        ("e1-redrawn", "no_path")
    ]


@pytest.mark.asyncio
async def test_a_line_moved_to_unjoined_ports_is_not_judged_for_the_line_on_its_old_ones(client):
    """The save wires nothing for the moved line and keeps the cable for the new one."""
    await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B, "eth1")]))
    saved = await _save(client, rid, _canvas([A, B], [("e1", A, B, "eth9"), ("e2", A, B, "eth1")]))
    assert [e["edge_id"] for e in saved["constrained_edges_skipped"]] == ["e1"]
    assert (await _ask(client, rid, [A, B, C])).json()["valid"] is True


@pytest.mark.asyncio
async def test_only_this_forks_wires_say_which_lines_are_judged(client):
    """Two reservations of one topology share its line ids and its ports. The line was
    wired in one fork and, saved before the cable existed, left unwired in the other."""
    canvas = _canvas([A, B], [("e1", A, B, "eth1")])
    unwired = await _saved_fork(client, canvas)
    cable = await _cable(A, B, "eth1")
    wired = await _saved_fork(client, canvas)
    await _pull(cable)
    assert (await _ask(client, wired, [A, B, C])).json()["valid"] is False
    assert (await _ask(client, unwired, [A, B, C])).json()["valid"] is True


@pytest.mark.asyncio
async def test_the_latest_saved_canvas_is_judged_never_the_draft(client):
    cable = await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B)]))
    draft = await client.put(
        f"/internal/forks/{rid}/canvas", json={"canvas_data": _canvas([C], [])}, headers=HDR
    )
    assert draft.status_code == 200
    await _pull(cable)
    body = (await _ask(client, rid, [A, B, C])).json()
    assert (body["valid"], body["device_ids"]) == (False, [A, B])


@pytest.mark.asyncio
async def test_a_fork_saved_with_no_canvas_is_valid_and_names_nothing(client):
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": [A]},
        headers=HDR,
    )
    body = (await _ask(client, rid, [A])).json()
    assert body == {"valid": True, "invalid_edges": [], "device_ids": [], "invalid_routes": []}


@pytest.mark.asyncio
async def test_a_saved_canvas_without_the_shape_is_409(client):
    rid = await _saved_fork(client, _canvas([A, B], []))
    async with Session() as db:
        await db.execute(update(ForkVersion).values(canvas_data={"nodes": [3], "edges": []}))
        await db.commit()
    assert (await _ask(client, rid, [A])).status_code == 409


@pytest.mark.asyncio
async def test_the_answer_changes_nothing(client):
    await _cable(A, B, "eth1")
    rid = await _saved_fork(client, _canvas([A, B], [("e1", A, B)]))

    async def state():
        async with Session() as db:
            fork = (await db.execute(select(ReservationFork))).scalar_one()
            versions = await db.scalar(select(func.count()).select_from(ForkVersion))
            wires = await db.scalar(select(func.count()).select_from(ForkConnection))
            return fork.canvas_data, fork.updated_at, versions, wires

    before = await state()
    assert (await _ask(client, rid, [A])).status_code == 200
    assert await state() == before


@pytest.mark.asyncio
async def test_the_device_set_is_required(client):
    rid = await _saved_fork(client, _canvas([A], []))
    resp = await client.post(f"/internal/forks/{rid}/validate", json={}, headers=HDR)
    assert resp.status_code == 422
