"""The delete-time reference check reads inventory's body only from a 200
(OPS-SECRET-14).

A non-200 answer is the fail-closed 503 whatever its body says, a body that reads as a
JSON list of objects included, and the empty list among those: a check that read the
body of any answer would take inventory's 404 or 500 carrying `[]` for "nothing
references this secret" and let the delete through. Inventory is stood in for at the
transport, through the real `call_service` on the service's pooled client
(`internal_client_lifespan`), both for the guard itself and for the admin and internal
deletes through their routes; each delete keeps the secret, seen by a read after it.
"""

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.services.inventory_guard import (
    UPSTREAM_ERROR_DETAIL,
    find_hypervisors_referencing_secret,
)
from app.services.keyring import bootstrap_keyring
from fastapi import HTTPException
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

INTERNAL = {"X-Internal-Token": "test-token"}  # conftest.py's INTERNAL_API_TOKEN
STATUSES = [201, 204, 301, 403, 404, 409, 500, 503]
HV_1, HV_2 = str(uuid.uuid4()), str(uuid.uuid4())
BODIES = {
    "empty-list": [],
    "one-hypervisor": [{"id": HV_1, "name": "Proxmox A"}],
    "two-hypervisors": [{"id": HV_1, "name": "A"}, {"id": HV_2, "name": "B"}],
}


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    monkeypatch.setattr(settings, "inventory_service_url", "http://inventory:8000")


@contextlib.asynccontextmanager
async def _inventory_answers(response: httpx.Response) -> AsyncIterator[list[str]]:
    """Inventory answering `response` through the pooled client; yields every path."""
    asked: list[str] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return response

    async with internal_client_lifespan(transport=httpx.MockTransport(_answer)):
        yield asked


@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
@pytest.mark.parametrize("status", STATUSES)
async def test_a_non_200_is_the_503_whatever_its_body(caplog, status, body):
    caplog.set_level(logging.ERROR, logger="app.services.inventory_guard")
    async with _inventory_answers(httpx.Response(status, json=body)) as asked:
        with pytest.raises(HTTPException) as refused:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert len(asked) == 1
    assert (refused.value.status_code, refused.value.detail) == (503, UPSTREAM_ERROR_DETAIL)
    assert [r.getMessage() for r in caplog.records] == [
        f"inventory service returned {status} while checking secret references"
    ]


@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
async def test_a_200_carrying_that_body_is_read(body):
    async with _inventory_answers(httpx.Response(200, json=body)):
        assert await find_hypervisors_referencing_secret(uuid.uuid4()) == body


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin"}, settings.secret_key, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with factory() as session:
        monkeypatch.setattr(
            app.state,
            "keyring",
            await bootstrap_keyring(session, kek_encoded=settings.secrets_kek),
            raising=False,
        )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.parametrize("status", [404, 500])
async def test_the_admin_delete_keeps_the_secret_on_a_non_200_carrying_an_empty_list(
    client, status
):
    resp = await client.post(
        "/secrets", json={"name": "kept", "data": {"k": "v"}}, headers=_admin()
    )
    secret_id = resp.json()["id"]
    async with _inventory_answers(httpx.Response(status, json=[])) as asked:
        resp = await client.delete(f"/secrets/{secret_id}", headers=_admin())
    assert asked == [f"/hypervisors/by-secret/{secret_id}/internal"]
    assert (resp.status_code, resp.json()) == (503, {"detail": UPSTREAM_ERROR_DETAIL})
    assert (await client.get(f"/secrets/{secret_id}", headers=_admin())).status_code == 200


@pytest.mark.parametrize("status", [404, 500])
async def test_the_internal_delete_keeps_the_secret_on_a_non_200_carrying_an_empty_list(
    client, status
):
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": "webhook-signing-key-kept",
            "type": "token",
            "data": {"hmac_key": "k"},
            "managed_by": "integration",
        },
        headers=INTERNAL,
    )
    secret_id = resp.json()["id"]
    async with _inventory_answers(httpx.Response(status, json=[])) as asked:
        resp = await client.delete(
            f"/internal/secrets/{secret_id}",
            params={"managed_by": "integration"},
            headers=INTERNAL,
        )
    assert asked == [f"/hypervisors/by-secret/{secret_id}/internal"]
    assert (resp.status_code, resp.json()) == (503, {"detail": UPSTREAM_ERROR_DETAIL})
    assert (await client.get(f"/secrets/{secret_id}", headers=_admin())).status_code == 200
