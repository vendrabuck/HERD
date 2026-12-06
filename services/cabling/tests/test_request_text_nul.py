"""Every request string cabling takes is classified, and each one bound for a text
column refuses a NUL character (issue #1764, TOPO-SHAPE-9).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
The names and descriptions TOPO-SHAPE-9 listed first are pinned by
`test_canvas_shape_routes.py`; this file adds a connection's text, a fork's author,
and the two text filters. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload, require_admin
from app.main import app
from app.models.connection import Connection
from app.models.fork import ReservationFork
from herd_common.column_text import (
    CANVAS,
    FILE,
    FIXED_SET,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    classification_problems,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_CANVAS = (CANVAS, "json column, judged by canvas_shape (TOPO-SHAPE-1)")
_FORMAT = (FIXED_SET, "the csv or json pattern")
CLASSIFICATION = {
    "TopologyCreate.name": (TEXT_COLUMN, "topologies.name"),
    "TopologyClone.name": (TEXT_COLUMN, "topologies.name"),
    "TopologyUpdate.name": (TEXT_COLUMN, "topologies.name"),
    "TopologyUpdate.description": (TEXT_COLUMN, "topologies.description"),
    "TopologyUpdate.canvas_data{key}": _CANVAS,
    "TopologyUpdate.canvas_data{value}": _CANVAS,
    "TopologyRestoreRequest.description": (TEXT_COLUMN, "topology_versions.description"),
    "TemplateCreate.name": (TEXT_COLUMN, "topology_templates.name"),
    "TemplateCreate.description": (TEXT_COLUMN, "topology_templates.description"),
    "TemplateCreate.canvas_data{key}": _CANVAS,
    "TemplateCreate.canvas_data{value}": _CANVAS,
    "TemplateUpdate.name": (TEXT_COLUMN, "topology_templates.name"),
    "TemplateUpdate.description": (TEXT_COLUMN, "topology_templates.description"),
    "TemplateUpdate.canvas_data{key}": _CANVAS,
    "TemplateUpdate.canvas_data{value}": _CANVAS,
    "TemplateFromTopologyRequest.name": (TEXT_COLUMN, "topology_templates.name"),
    "TemplateFromTopologyRequest.description": (TEXT_COLUMN, "topology_templates.description"),
    "InstantiateRequest.name": (TEXT_COLUMN, "topologies.name"),
    "InstantiateRequest.role_assignments{key}": (
        FIXED_SET,
        "matched against the template's own roles, never stored",
    ),
    "ConnectionCreate.port_a": (TEXT_COLUMN, "connections.port_a"),
    "ConnectionCreate.port_b": (TEXT_COLUMN, "connections.port_b"),
    "ConnectionCreate.connection_type": (TEXT_COLUMN, "connections.connection_type"),
    "ConnectionCreate.notes": (TEXT_COLUMN, "connections.notes"),
    "ForkCreate.created_by": (TEXT_COLUMN, "fork_connections and fork_l3_routes created_by"),
    "ForkSaveRequest.created_by": (TEXT_COLUMN, "fork_connections and fork_l3_routes created_by"),
    "ForkSaveRequest.canvas_data{key}": _CANVAS,
    "ForkSaveRequest.canvas_data{value}": _CANVAS,
    "ForkCanvasUpdate.canvas_data{key}": _CANVAS,
    "ForkCanvasUpdate.canvas_data{value}": _CANVAS,
    "GET /topologies query search": (TEXT_COLUMN, "matched against topologies.name"),
    "GET /connections/internal/by-port query port_name": (
        TEXT_COLUMN,
        "compared with connections.port_a and port_b",
    ),
    "GET /topologies/export query format": _FORMAT,
    "POST /topologies/import query format": _FORMAT,
    "POST /topologies/import body file": (
        FILE,
        "parsed by the import, which holds each record's name to TOPO-BULK-10",
    ),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
INTERNAL = {"X-Internal-Token": "test-token"}
NUL_TEXT = ["\x00", "ge-0/0/1\x00", "\x00ge-0/0/1"]


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    app.dependency_overrides[require_admin] = lambda: ADMIN
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


def _nul_items(resp) -> list[tuple]:
    assert resp.status_code == 422, resp.text
    return [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]]


def _connection(field: str, text: str) -> dict:
    body = {
        "device_a_id": str(uuid.uuid4()),
        "port_a": "ge-0/0/1",
        "device_b_id": str(uuid.uuid4()),
        "port_b": "ge-0/0/2",
    }
    return {**body, field: text}


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize("field", ["port_a", "port_b", "connection_type", "notes"])
async def test_a_connection_with_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, text, field
):
    single = await client.post("/connections", json=_connection(field, text))
    assert _nul_items(single) == [(NUL_TEXT_TYPE, ["body", field], NUL_TEXT_MESSAGE)]
    bulk = await client.post("/connections/bulk", json={"items": [_connection(field, text)]})
    assert _nul_items(bulk) == [(NUL_TEXT_TYPE, ["body", "items", 0, field], NUL_TEXT_MESSAGE)]
    async with session_factory() as session:
        assert (await session.execute(select(Connection))).scalars().all() == []


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_a_fork_whose_author_holds_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, text
):
    reservation_id = str(uuid.uuid4())
    created = await client.post(
        "/internal/forks",
        json={"reservation_id": reservation_id, "created_by": text, "member_device_ids": []},
        headers=INTERNAL,
    )
    assert _nul_items(created) == [(NUL_TEXT_TYPE, ["body", "created_by"], NUL_TEXT_MESSAGE)]
    saved = await client.post(
        f"/internal/forks/{reservation_id}/save",
        json={
            "canvas_data": {"nodes": [], "edges": []},
            "created_by": text,
            "member_device_ids": [],
        },
        headers=INTERNAL,
    )
    assert _nul_items(saved) == [(NUL_TEXT_TYPE, ["body", "created_by"], NUL_TEXT_MESSAGE)]
    async with session_factory() as session:
        assert (await session.execute(select(ReservationFork))).scalars().all() == []


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("path", "params", "name", "headers"),
    [
        ("/topologies", {"search": "{text}"}, "search", {}),
        (
            "/connections/internal/by-port",
            {"device_id": str(uuid.uuid4()), "port_name": "{text}"},
            "port_name",
            INTERNAL,
        ),
    ],
    ids=["topologies-search", "by-port-port_name"],
)
async def test_a_filter_holding_a_nul_is_a_422_naming_it(client, text, path, params, name, headers):
    sent = {key: (text if value == "{text}" else value) for key, value in params.items()}
    resp = await client.get(path, params=sent, headers=headers)
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["query", name], NUL_TEXT_MESSAGE)]
