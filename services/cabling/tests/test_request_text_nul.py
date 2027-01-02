"""Every request string cabling takes is classified, each one bound for a text column
refuses a NUL character (issue #1764, TOPO-SHAPE-9), and each one written to a
`String(n)` column is bounded by `n` (issue #1803, TOPO-SHAPE-11).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
The names and descriptions TOPO-SHAPE-9 listed first are pinned by
`test_canvas_shape_routes.py`; this file adds a connection's text, a fork's author,
and the two text filters. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal; a
leaf written to a column names it (`written_to`), and the check reads the column's
length from the model. PostgreSQL refuses a value longer than a `varchar(n)` (SQLSTATE
22001) where SQLite stores it: `test_fork_author_bound_live_pg.py` is the proof against
the real columns.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload, require_admin
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkL3Route, ReservationFork
from app.models.template import TopologyTemplate
from app.models.topology import Topology, TopologyVersion
from herd_common.column_text import (
    CANVAS,
    COMPARED_WITH_TEXT,
    FILE,
    FIXED_SET,
    classification_problems,
    column_coverage_problems,
    column_length,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_CANVAS = (CANVAS, "json column, judged by canvas_shape (TOPO-SHAPE-1)")
_FORMAT = (FIXED_SET, "the csv or json pattern")
CLASSIFICATION = {
    "TopologyCreate.name": written_to(Topology.name, TopologyVersion.name),
    "TopologyClone.name": written_to(Topology.name, TopologyVersion.name),
    "TopologyUpdate.name": written_to(Topology.name, TopologyVersion.name),
    "TopologyUpdate.description": written_to(TopologyVersion.description),
    "TopologyUpdate.canvas_data{key}": _CANVAS,
    "TopologyUpdate.canvas_data{value}": _CANVAS,
    "TopologyRestoreRequest.description": written_to(TopologyVersion.description),
    "TemplateCreate.name": written_to(TopologyTemplate.name),
    "TemplateCreate.description": written_to(TopologyTemplate.description),
    "TemplateCreate.canvas_data{key}": _CANVAS,
    "TemplateCreate.canvas_data{value}": _CANVAS,
    "TemplateUpdate.name": written_to(TopologyTemplate.name),
    "TemplateUpdate.description": written_to(TopologyTemplate.description),
    "TemplateUpdate.canvas_data{key}": _CANVAS,
    "TemplateUpdate.canvas_data{value}": _CANVAS,
    "TemplateFromTopologyRequest.name": written_to(TopologyTemplate.name),
    "TemplateFromTopologyRequest.description": written_to(TopologyTemplate.description),
    "InstantiateRequest.name": written_to(Topology.name, TopologyVersion.name),
    "InstantiateRequest.role_assignments{key}": (
        FIXED_SET,
        "matched against the template's own roles, never stored",
    ),
    "ConnectionCreate.port_a": written_to(Connection.port_a),
    "ConnectionCreate.port_b": written_to(Connection.port_b),
    "ConnectionCreate.connection_type": written_to(Connection.connection_type),
    "ConnectionCreate.notes": written_to(Connection.notes),
    "ForkCreate.created_by": written_to(ForkConnection.created_by, ForkL3Route.created_by),
    **{
        f"InstanceDevice.{field}": (CANVAS, "json column, and the node drawn from it")
        for field in (
            "name",
            "topology_type",
            "connection_type",
            "template_name",
            "template_icon",
        )
    },
    "ForkSaveRequest.created_by": written_to(ForkConnection.created_by, ForkL3Route.created_by),
    "ForkSaveRequest.canvas_data{key}": _CANVAS,
    "ForkSaveRequest.canvas_data{value}": _CANVAS,
    "ForkCanvasUpdate.canvas_data{key}": _CANVAS,
    "ForkCanvasUpdate.canvas_data{value}": _CANVAS,
    "GET /topologies query search": (COMPARED_WITH_TEXT, "matched against topologies.name"),
    "GET /connections/internal/by-port query port_name": (
        COMPARED_WITH_TEXT,
        "connections.port_a and port_b",
    ),
    "GET /topologies/export query format": _FORMAT,
    "POST /topologies/import query format": _FORMAT,
    "POST /topologies/import body file": (
        FILE,
        "parsed by the import, which holds each record's name to TOPO-BULK-10",
    ),
}


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803). A canvas is a `CANVAS` leaf the walk does not enter: what a fork
# writes from one is held by the check named in its reason.
_FROM_TOKEN = "the caller's username from the token, which auth holds to varchar(100)"
_ROUTE_FIELD = (
    "read from a canvas node's data.l3, which l3_intent's parser holds to 64 "
    "characters, refusing an IPv6 zone id in a destination (TOPO-L3-1, TOPO-SHAPE-11)"
)
COLUMN_EXEMPTIONS = {
    "connections.created_by": _FROM_TOKEN,
    "connections.modified_by": _FROM_TOKEN,
    "connections.sharing": "one of the two fixed values a Literal admits, exclusive or shared",
    "topologies.owner_name": _FROM_TOKEN,
    "topology_templates.owner_name": _FROM_TOKEN,
    "topology_versions.author_name": _FROM_TOKEN,
    "reservation_fork.status": "a fork status the service sets",
    "fork_connections.layer": "L1, set by the wiring resolver",
    "fork_connections.port_a": (
        "a port of the physical connection a resolved path crosses, read from "
        "connections.port_a or port_b, which ConnectionCreate holds to 255"
    ),
    "fork_connections.port_b": (
        "a port of the physical connection a resolved path crosses, read from "
        "connections.port_a or port_b, which ConnectionCreate holds to 255"
    ),
    "fork_connections.edge_key": (
        "a canvas edge id, which canvas_shape holds to MAX_EDGE_ID_LENGTH (255) on "
        "every canvas a request sends and on the parent canvas a fork copies (TOPO-SHAPE-1)"
    ),
    "fork_l3_routes.destination": _ROUTE_FIELD,
    "fork_l3_routes.interface": _ROUTE_FIELD,
    "fork_l3_routes.next_hop": _ROUTE_FIELD,
    "fork_l3_routes.virtual_router": _ROUTE_FIELD,
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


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
    assert (single.status_code, single.json()) == (422, nul_text_refusal("body", field))
    bulk = await client.post("/connections/bulk", json={"items": [_connection(field, text)]})
    assert (bulk.status_code, bulk.json()) == (422, nul_text_refusal("body", "items", 0, field))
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
    assert (created.status_code, created.json()) == (422, nul_text_refusal("body", "created_by"))
    saved = await client.post(
        f"/internal/forks/{reservation_id}/save",
        json={
            "canvas_data": {"nodes": [], "edges": []},
            "created_by": text,
            "member_device_ids": [],
        },
        headers=INTERNAL,
    )
    assert (saved.status_code, saved.json()) == (422, nul_text_refusal("body", "created_by"))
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
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))


# A fork's author is bounded by its columns (issue #1803) ------------------------------


def _fork_requests(reservation_id: str, created_by: str) -> list[tuple[str, dict]]:
    return [
        (
            "/internal/forks",
            {"reservation_id": reservation_id, "created_by": created_by, "member_device_ids": []},
        ),
        (
            f"/internal/forks/{reservation_id}/save",
            {
                "canvas_data": {"nodes": [], "edges": []},
                "created_by": created_by,
                "member_device_ids": [],
            },
        ),
    ]


async def test_a_fork_whose_author_is_one_past_its_column_is_a_422_and_stores_nothing(
    client, session_factory
):
    length = column_length(ForkConnection.created_by)
    for path, body in _fork_requests(str(uuid.uuid4()), "a" * (length + 1)):
        resp = await client.post(path, json=body, headers=INTERNAL)
        assert (resp.status_code, resp.json()) == (
            422,
            {
                "detail": [
                    {
                        "type": "string_too_long",
                        "loc": ["body", "created_by"],
                        "msg": f"String should have at most {length} characters",
                    }
                ]
            },
        ), path
    async with session_factory() as session:
        assert (await session.execute(select(ReservationFork))).scalars().all() == []


async def test_a_fork_whose_author_is_at_its_column_length_is_created_and_saved(
    client, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    reservation_id = str(uuid.uuid4())
    author = "\U0001d11e" * column_length(ForkConnection.created_by)
    (create_path, create_body), (save_path, save_body) = _fork_requests(reservation_id, author)
    created = await client.post(create_path, json=create_body, headers=INTERNAL)
    assert created.status_code == 201, created.text
    saved = await client.post(save_path, json=save_body, headers=INTERNAL)
    assert saved.status_code == 200, saved.text
