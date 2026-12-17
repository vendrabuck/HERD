"""`POST /internal/wiring/unreleased-ports` (ADR 0019 phase 1, the contract cabling calls).

Cabling asks it before it makes a connection shared. One entry per port, reservation,
and layer with a wiring row in any status but RELEASED, sorted by device_id, port, layer,
and reservation_id; 1 to 200 ports; X-Internal-Token only; a read that changes nothing.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

URL = "/internal/wiring/unreleased-ports"
TOKEN = {"X-Internal-Token": "test-token"}

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Sessions = async_sessionmaker(engine, expire_on_commit=False)

SW_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
SW_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
RES_1 = uuid.UUID("10000000-0000-0000-0000-000000000001")
RES_2 = uuid.UUID("20000000-0000-0000-0000-000000000002")
VA = uuid.uuid4()


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _db():
    async with Sessions() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _l1(switch, a, b, res, status="ACTIVE", intended="ACTIVE"):
    return L1ConnectionAssignment(
        reservation_id=res,
        switch_device_id=switch,
        port_a=a,
        port_b=b,
        status=status,
        intended=intended,
    )


def _l2(switch, port, res, status="ACTIVE", intended="ACTIVE"):
    return L2PortAssignment(
        reservation_id=res,
        vlan_assignment_id=VA,
        switch_device_id=switch,
        port=port,
        status=status,
        intended=intended,
    )


def _l3(device, interfaces, res, status="ACTIVE"):
    return RouteAssignment(
        reservation_id=res,
        device_id=device,
        routes=[
            {"destination": f"10.{n}.0.0/24", "next_hop": None, "interface": i}
            for n, i in enumerate(interfaces)
        ],
        status=status,
        intended="ACTIVE",
    )


async def _seed(*rows):
    async with Sessions() as s:
        s.add_all(rows)
        await s.commit()


def _ask(*ports):
    return {"ports": [{"device_id": str(d), "port": p} for d, p in ports]}


def _held(device, port, res, layer):
    return {"device_id": str(device), "port": port, "reservation_id": str(res), "layer": layer}


async def test_every_layer_holds_a_port_with_a_row_not_released(client):
    await _seed(
        _l1(SW_A, "e1", "e2", RES_2),
        _l1(SW_A, "e3", "e4", RES_1, status="FAILED", intended="RELEASED"),
        _l2(SW_A, "e1", RES_1, status="FAILED"),
        _l3(SW_A, ["e1", "e9"], RES_1),
        _l2(SW_B, "e1", RES_1),
    )
    resp = await client.post(URL, json=_ask((SW_A, "e1"), (SW_A, "e4")), headers=TOKEN)
    assert resp.status_code == 200
    assert resp.json() == {
        "held": [
            _held(SW_A, "e1", RES_2, "L1"),
            _held(SW_A, "e1", RES_1, "L2"),
            _held(SW_A, "e1", RES_1, "L3"),
            _held(SW_A, "e4", RES_1, "L1"),
        ]
    }


async def test_released_rows_and_other_ports_and_devices_hold_nothing(client):
    await _seed(
        _l1(SW_A, "e1", "e2", RES_1, status="RELEASED", intended="RELEASED"),
        _l2(SW_A, "e1", RES_1, status="RELEASED", intended="RELEASED"),
        _l3(SW_A, ["e1"], RES_1, status="RELEASED"),
        _l2(SW_A, "e5", RES_1),
        _l2(SW_B, "e1", RES_1),
        _l3(SW_B, ["e1"], RES_2),
    )
    resp = await client.post(URL, json=_ask((SW_A, "e1"), (SW_B, "e7")), headers=TOKEN)
    assert resp.status_code == 200
    assert resp.json() == {"held": []}


async def test_entries_are_sorted_and_each_appears_once(client):
    await _seed(
        _l2(SW_B, "e1", RES_2),
        _l2(SW_B, "e1", RES_1, status="FAILED"),
        _l1(SW_A, "e2", "e1", RES_1),
        _l1(SW_A, "e1", "e3", RES_1, status="FAILED"),
    )
    resp = await client.post(
        URL, json=_ask((SW_B, "e1"), (SW_A, "e1"), (SW_A, "e1"), (SW_A, "e2")), headers=TOKEN
    )
    assert resp.json()["held"] == [
        _held(SW_A, "e1", RES_1, "L1"),
        _held(SW_A, "e2", RES_1, "L1"),
        _held(SW_B, "e1", RES_1, "L2"),
        _held(SW_B, "e1", RES_2, "L2"),
    ]


async def test_the_read_changes_nothing(client):
    await _seed(_l1(SW_A, "e1", "e2", RES_1), _l2(SW_A, "e1", RES_1))

    async def snapshot():
        async with Sessions() as s:
            l1 = [
                (r.id, r.status)
                for r in (await s.execute(select(L1ConnectionAssignment))).scalars()
            ]
            l2 = [(r.id, r.status) for r in (await s.execute(select(L2PortAssignment))).scalars()]
            return l1, l2

    before = await snapshot()
    await client.post(URL, json=_ask((SW_A, "e1")), headers=TOKEN)
    assert await snapshot() == before


@pytest.mark.parametrize("count", [0, 201])
async def test_no_ports_or_more_than_two_hundred_is_422(client, count):
    body = _ask(*[(SW_A, f"e{n}") for n in range(count)])
    resp = await client.post(URL, json=body, headers=TOKEN)
    assert resp.status_code == 422


async def test_two_hundred_ports_are_answered(client):
    resp = await client.post(URL, json=_ask(*[(SW_A, f"e{n}") for n in range(200)]), headers=TOKEN)
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"ports": [{"device_id": "not-a-uuid", "port": "e1"}]},
        {"ports": [{"device_id": str(SW_A)}]},
        {"ports": [{"device_id": str(SW_A), "port": "e\u0000"}]},
        {"ports": [{"device_id": str(SW_A), "port": "e" * 256}]},
        {},
    ],
    ids=["bad-uuid", "no-port", "nul", "too-long", "no-ports-key"],
)
async def test_a_malformed_body_is_422(client, body):
    resp = await client.post(URL, json=body, headers=TOKEN)
    assert resp.status_code == 422


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Token": "wrong"}])
async def test_the_route_takes_only_the_internal_token(client, headers):
    resp = await client.post(URL, json=_ask((SW_A, "e1")), headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}
