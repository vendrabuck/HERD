"""Tests for the internal-token-guarded POST /internal/check (issue #704).

Fire-time authority re-check: the inventory apply-job scheduler has only a
job's created_by user_id, not a bearer token, so it cannot call the
JWT-guarded POST /check. This route runs the same grant evaluation with
group membership resolved through auth's internal-token-guarded route
instead of the forwarded JWT.
"""

import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers.grants import get_current_user_payload
from app.services.auth_client import GROUPS_UNAVAILABLE_DETAIL
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

INTERNAL_TOKEN = "test-internal-token-704"  # noqa: S105

_user_id = uuid.uuid4()
_group_id = uuid.uuid4()
_device_id = uuid.uuid4()


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _seed_grant(permission: str = "manage") -> None:
    async with TestSessionLocal() as session:
        session.add(
            ResourceGrant(
                group_id=_group_id,
                resource_type="device",
                resource_id=_device_id,
                permission=permission,
                granted_by=None,
            )
        )
        await session.commit()


def _body(permission: str = "manage") -> dict:
    return {
        "user_id": str(_user_id),
        "resource_type": "device",
        "resource_id": str(_device_id),
        "permission": permission,
    }


@pytest.fixture
async def internal_client(monkeypatch):
    monkeypatch.setattr("app.routers.internal.settings.internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
@patch("app.routers.internal.fetch_user_groups_internal", new_callable=AsyncMock)
async def test_internal_check_allowed(mock_fetch, internal_client):
    mock_fetch.return_value = [_group_id]
    await _seed_grant(permission="manage")
    resp = await internal_client.post(
        "/internal/check", json=_body(), headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["allowed"] is True
    assert len(data["grants"]) == 1


@pytest.mark.asyncio
@patch("app.routers.internal.fetch_user_groups_internal", new_callable=AsyncMock)
async def test_internal_check_denied_no_grant(mock_fetch, internal_client):
    mock_fetch.return_value = [_group_id]
    resp = await internal_client.post(
        "/internal/check", json=_body(), headers={"X-Internal-Token": INTERNAL_TOKEN}
    )
    assert resp.status_code == 200
    assert resp.json()["allowed"] is False


# --- what the routes answer when auth does not (issue #2254) ------------------

GROUPS = [{"id": str(_group_id), "name": "G"}]


def _raises(exc: Exception):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def _answers(status: int, body: object):
    return lambda _request: httpx.Response(status, json=body)


_AUTH_SILENT = {
    "connection refused": _raises(httpx.ConnectError("down")),
    "timeout": _raises(httpx.ReadTimeout("slow")),
    "500": _answers(500, GROUPS),
    "503": _answers(503, {"detail": "down"}),
    "403": _answers(403, {"detail": "Invalid internal token"}),
    "unusable body": _answers(200, {"id": str(_group_id)}),
}
_CHECK = {k: v for k, v in _body().items() if k != "resource_id"}
# Every route that resolves a user's groups: (method, path, how the question is sent,
# the answer when nothing is granted).
_ROUTES = {
    "check": ("POST", "/check", {"json": _body()}, {"allowed": False, "grants": []}),
    "batch check": (
        "POST",
        "/check/batch",
        {"json": {**_CHECK, "resource_ids": [str(_device_id)]}},
        {"results": {str(_device_id): False}},
    ),
    "resource list": ("GET", "/resources", {"params": _CHECK}, []),
    "internal check": (
        "POST",
        "/internal/check",
        {"json": _body()},
        {"allowed": False, "grants": []},
    ),
}


async def _ask(client: AsyncClient, route: str, auth_answer) -> httpx.Response:
    """The route's answer with a grant stored and the auth service answering as given."""
    await _seed_grant()
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(_user_id),
        "role": "user",
    }
    method, path, sent, _ = _ROUTES[route]
    headers = {"X-Internal-Token": INTERNAL_TOKEN, "Authorization": "Bearer t"}
    async with internal_client_lifespan(transport=httpx.MockTransport(auth_answer)):
        return await client.request(method, path, headers=headers, **sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", list(_AUTH_SILENT))
@pytest.mark.parametrize("route", list(_ROUTES))
async def test_a_route_that_cannot_read_the_groups_answers_503(internal_client, route, auth):
    """Never "not allowed", which would be an answer nobody gave, and never a yes."""
    resp = await _ask(internal_client, route, _AUTH_SILENT[auth])
    assert (resp.status_code, resp.json()) == (503, {"detail": GROUPS_UNAVAILABLE_DETAIL})


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(_ROUTES))
async def test_an_account_auth_refuses_is_a_real_no(internal_client, route):
    refused = 404 if route == "internal check" else 401
    resp = await _ask(internal_client, route, _answers(refused, {"detail": "refused"}))
    assert (resp.status_code, resp.json()) == (200, _ROUTES[route][3])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(_ROUTES))
@pytest.mark.parametrize("groups", [GROUPS, []], ids=["granted group", "no groups"])
async def test_the_groups_auth_names_decide(internal_client, route, groups):
    resp = await _ask(internal_client, route, _answers(200, groups))
    assert resp.status_code == 200
    assert (resp.json() == _ROUTES[route][3]) is (groups == [])


@pytest.mark.asyncio
async def test_internal_check_requires_valid_token(internal_client):
    resp = await internal_client.post(
        "/internal/check", json=_body(), headers={"X-Internal-Token": "wrong"}
    )
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


@pytest.mark.asyncio
async def test_internal_check_requires_token_header(internal_client):
    resp = await internal_client.post("/internal/check", json=_body())
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_internal_check_503_when_token_not_configured(monkeypatch):
    monkeypatch.setattr("app.routers.internal.settings.internal_api_token", "")
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/internal/check", json=_body(), headers={"X-Internal-Token": "anything"}
        )
    app.dependency_overrides.clear()
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Internal API token not configured"}
