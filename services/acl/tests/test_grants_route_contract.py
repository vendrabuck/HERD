"""Route contract of the acl service that no behavior test reached (issue #1849).

- `GET /grants` pagination: `skip` defaults to 0 and is at least 0; `limit` defaults to
  50 and runs from 1 to 500. Each bound is pinned on both sides.
- Each route's declared response model, read from the service's OpenAPI document: a
  route whose model is dropped still answers the same JSON for the rows these tests
  store, so the document is where the declaration shows.
- The grants router builds its token check with the configured `ALGORITHM`
  (IAM-JWT-5), pinned by loading the router module again under a non-default
  algorithm.
"""

import importlib.util
import uuid

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers import grants as grants_module
from app.routers import internal as internal_module
from app.routers.grants import bearer_scheme, get_current_user_payload, require_admin
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_admin_id = uuid.uuid4()


async def _override_get_db():
    async with SessionLocal() as session:
        yield session


def _admin_payload():
    return {"sub": str(_admin_id), "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def admin_client():
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _admin_payload
    app.dependency_overrides[require_admin] = _admin_payload
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="test-token"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed(count: int) -> None:
    async with SessionLocal() as session:
        session.add_all(
            ResourceGrant(
                group_id=uuid.uuid4(),
                resource_type="device",
                resource_id=uuid.uuid4(),
                permission="view",
            )
            for _ in range(count)
        )
        await session.commit()


# --- GET /grants pagination defaults and bounds ---


@pytest.mark.asyncio
async def test_list_grants_route_defaults_to_skip_0_and_limit_50(admin_client):
    """51 grants stored: with no `skip` or `limit` the page is the first 50, and the
    answer names the defaults it used."""
    await _seed(51)
    resp = await admin_client.get("/grants")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["skip"], data["limit"], data["total"]) == (0, 50, 51)
    assert len(data["items"]) == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value"),
    [("skip", 0), ("limit", 1), ("limit", 500)],
)
async def test_list_grants_route_accepts_each_bound(admin_client, name, value):
    resp = await admin_client.get("/grants", params={name: value})
    assert resp.status_code == 200
    assert resp.json()[name] == value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value", "error_type", "msg"),
    [
        ("skip", -1, "greater_than_equal", "Input should be greater than or equal to 0"),
        ("limit", 0, "greater_than_equal", "Input should be greater than or equal to 1"),
        ("limit", 501, "less_than_equal", "Input should be less than or equal to 500"),
    ],
)
async def test_list_grants_route_refuses_one_past_each_bound(
    admin_client, name, value, error_type, msg
):
    resp = await admin_client.get("/grants", params={name: value})
    assert resp.status_code == 422
    assert resp.json() == {"detail": [{"type": error_type, "loc": ["query", name], "msg": msg}]}


# --- declared response models ---

# Every route of the two routers, by method and path, to the schema its success answer
# declares in the OpenAPI document; None for a route that answers no body.
EXPECTED_RESPONSE_SCHEMA = {
    ("POST", "/grants"): ("201", {"$ref": "#/components/schemas/GrantResponse"}),
    ("GET", "/grants"): ("200", {"$ref": "#/components/schemas/PaginatedGrantResponse"}),
    ("GET", "/grants/{grant_id}"): ("200", {"$ref": "#/components/schemas/GrantResponse"}),
    ("DELETE", "/grants/{grant_id}"): ("204", None),
    ("POST", "/check"): ("200", {"$ref": "#/components/schemas/CheckResponse"}),
    ("POST", "/check/batch"): ("200", {"$ref": "#/components/schemas/BatchCheckResponse"}),
    ("GET", "/resources"): (
        "200",
        {
            "type": "array",
            "items": {"$ref": "#/components/schemas/ResourceRef"},
            "title": "Response Get Resources Endpoint Resources Get",
        },
    ),
    ("POST", "/internal/check"): ("200", {"$ref": "#/components/schemas/CheckResponse"}),
}


def test_the_expected_table_names_every_route_of_both_routers():
    routes = {
        (method, route.path)
        for module in (grants_module, internal_module)
        for route in module.router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert routes == set(EXPECTED_RESPONSE_SCHEMA)


@pytest.mark.parametrize(("method", "path"), sorted(EXPECTED_RESPONSE_SCHEMA), ids=lambda v: str(v))
def test_each_route_declares_its_response_model(method, path):
    status, schema = EXPECTED_RESPONSE_SCHEMA[(method, path)]
    operation = app.openapi()["paths"][path][method.lower()]
    answer = operation["responses"][status]
    if schema is None:
        assert "content" not in answer
    else:
        assert answer["content"]["application/json"]["schema"] == schema


# --- the token check uses the configured algorithm ---


def _grants_router_loaded_under(monkeypatch, algorithm: str):
    """Run `app/routers/grants.py` again, as a module of its own, with `settings.algorithm`
    set, so its module-level `make_auth_dependencies` call reads that value. The app's
    own router module is not touched."""
    monkeypatch.setattr(settings, "algorithm", algorithm)
    spec = importlib.util.spec_from_file_location("acl_grants_router_probe", grants_module.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_token_check_uses_the_configured_algorithm(monkeypatch):
    probe = _grants_router_loaded_under(monkeypatch, "HS384")
    claims = {"sub": str(uuid.uuid4()), "role": "user"}

    def credentials(algorithm: str) -> HTTPAuthorizationCredentials:
        token = jwt.encode(claims, settings.secret_key, algorithm=algorithm)
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    assert probe.get_current_user_payload(credentials("HS384")) == claims
    with pytest.raises(HTTPException) as refused:
        probe.get_current_user_payload(credentials("HS256"))
    assert refused.value.status_code == 401
    assert refused.value.detail == "Could not validate credentials"
