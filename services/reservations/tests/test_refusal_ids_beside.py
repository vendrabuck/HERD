"""A refused create or edit that names things by id answers the ids as data too.

Issue #2152 (RES-CREATE-23): the sentence in `detail` keeps its ids for machine readers,
and the same ids stand beside it, so the web app writes its own sentence with names.
Driven through the real routes, with inventory and cabling answered by respx.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import respx
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

Session = async_sessionmaker(engine, expire_on_commit=False)

INV = "http://inventory:8000"
CAB = "http://cabling:8000"
OWNER = uuid.uuid4()
HELD, GONE, HIDDEN = (str(uuid.uuid4()) for _ in range(3))
TEMPLATE = str(uuid.uuid4())
TOPOLOGY = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db():
    async with Session() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="caller-jwt"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _device(device_id: str) -> dict:
    return {
        "id": device_id,
        "name": "dut",
        "status": "AVAILABLE",
        "topology_type": "PHYSICAL",
        "exclusive": True,
    }


def _inventory_answers(*device_ids: str) -> None:
    respx.post(f"{INV}/devices/batch").respond(
        200, json={"items": [_device(d) for d in device_ids], "total": len(device_ids)}
    )


def _booking(**fields) -> dict:
    return {
        "device_ids": [HELD],
        "start_time": (NOW + timedelta(days=1)).isoformat(),
        "end_time": (NOW + timedelta(days=2)).isoformat(),
        **fields,
    }


async def _count() -> int:
    async with Session() as s:
        return await s.scalar(select(func.count()).select_from(Reservation))


async def test_a_create_naming_devices_inventory_leaves_out_lists_them_beside_the_sentence(client):
    """A deleted device and one the caller may not see are both only absent from the
    answer, so the refusal says the same of each."""
    with respx.mock:
        _inventory_answers(HELD)
        resp = await client.post("/", json=_booking(device_ids=[HELD, GONE, HIDDEN]))
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": f"Device {GONE} not found in inventory",
        "missing_device_ids": [GONE, HIDDEN],
    }
    assert await _count() == 0


async def test_an_edit_naming_a_missing_device_lists_it_beside_the_sentence(client):
    async with Session() as s:
        reservation = Reservation(
            user_id=OWNER,
            topology_type=TopologyType.PHYSICAL,
            start_time=NOW + timedelta(days=1),
            end_time=NOW + timedelta(days=2),
            status=ReservationStatus.PENDING,
        )
        s.add(reservation)
        await s.flush()
        s.add(ReservationDevice(reservation_id=reservation.id, device_id=uuid.UUID(HELD)))
        await s.commit()
        rid = reservation.id
    with respx.mock:
        _inventory_answers(HELD)
        resp = await client.patch(f"/{rid}", json={"device_ids": [HELD, GONE]})
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": f"Device {GONE} not found in inventory",
        "missing_device_ids": [GONE],
    }


async def test_a_dynamic_request_naming_a_missing_template_lists_it_beside_the_sentence(client):
    with respx.mock:
        respx.get(f"{INV}/templates/{TEMPLATE}").respond(404)
        resp = await client.post(
            "/", json=_booking(device_ids=[], dynamic_requests=[{"template_id": TEMPLATE}])
        )
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": f"Template {TEMPLATE} not found in inventory",
        "missing_template_ids": [TEMPLATE],
    }


async def test_unreachable_edges_name_their_two_devices_beside_the_sentence(client):
    with respx.mock:
        _inventory_answers(HELD, GONE)
        respx.post(f"{CAB}/topologies/{TOPOLOGY}/validate/internal").respond(
            200,
            json={
                "valid": False,
                "device_ids": [HELD, GONE],
                "invalid_edges": [
                    {
                        "edge_id": "e-1",
                        "source_device_id": HELD,
                        "target_device_id": GONE,
                        "reason": "no_path",
                    },
                    {"edge_id": "e-2", "source_device_id": HELD, "target_device_id": None},
                ],
            },
        )
        resp = await client.post("/", json=_booking(device_ids=[HELD, GONE], topology_id=TOPOLOGY))
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": (
            "Topology has unreachable edges in the cabling graph: e-1 (no_path), e-2 (invalid)"
        ),
        "unreachable_edges": [
            {"source_device_id": HELD, "target_device_id": GONE, "reason": "no_path"},
            {"source_device_id": HELD, "target_device_id": None, "reason": "invalid"},
        ],
    }


async def test_a_refusal_that_names_no_id_answers_its_sentence_alone(client):
    with respx.mock:
        respx.get(f"{INV}/templates/{TEMPLATE}").respond(
            200,
            json={"id": TEMPLATE, "name": None, "template_type": "physical", "sections": []},
        )
        resp = await client.post(
            "/", json=_booking(device_ids=[], dynamic_requests=[{"template_id": TEMPLATE}])
        )
    assert resp.status_code == 422
    # A template with no name reads as words, never as its id.
    assert resp.json() == {"detail": "The following templates are not dynamic templates: unnamed"}
