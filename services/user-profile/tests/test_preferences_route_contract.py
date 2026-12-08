"""Route contract of the user-profile service that the behavior tests did not reach.

- Each preferences route declares `PreferencesResponse` as its answer in the service's
  OpenAPI document (OPS-PREF-1). A route whose model is dropped still answers the same
  JSON, since `_answer` builds a `PreferencesResponse` itself, so the document is where
  the declaration shows.
- The preferences router builds its token check with the configured `ALGORITHM`
  (IAM-JWT-5), pinned by loading the router module again under a non-default
  algorithm.
- The internal read refuses every caller without the configured token with 401 and the
  exact body `{"detail": "Invalid internal token"}` (OPS-PREF-7), and creates nothing
  for a refused caller.
"""

import importlib.util
import uuid

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers import preferences as preferences_module
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# --- declared response models ---

_PREFERENCES = {"$ref": "#/components/schemas/PreferencesResponse"}
# Every route of the preferences router, by method and path, to the schema its 200
# answer declares in the OpenAPI document.
EXPECTED_RESPONSE_SCHEMA = {
    ("GET", "/preferences"): _PREFERENCES,
    ("PUT", "/preferences"): _PREFERENCES,
    ("PATCH", "/preferences"): _PREFERENCES,
    ("DELETE", "/preferences"): _PREFERENCES,
    ("GET", "/preferences/internal"): _PREFERENCES,
}


def test_the_expected_table_names_every_route_of_the_router():
    routes = {
        (method, route.path)
        for route in preferences_module.router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert routes == set(EXPECTED_RESPONSE_SCHEMA)


@pytest.mark.parametrize(("method", "path"), sorted(EXPECTED_RESPONSE_SCHEMA), ids=str)
def test_each_route_declares_its_response_model(method, path):
    operation = app.openapi()["paths"][path][method.lower()]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == EXPECTED_RESPONSE_SCHEMA[(method, path)]
    assert set(app.openapi()["components"]["schemas"]["PreferencesResponse"]["properties"]) == {
        "user_id",
        "saved_filters",
        "page_sizes",
        "extras",
        "updated_at",
    }


# --- the token check uses the configured algorithm ---


def _router_loaded_under(monkeypatch, algorithm: str):
    """Run `app/routers/preferences.py` again, as a module of its own, with
    `settings.algorithm` set, so its module-level `make_auth_dependencies` call reads
    that value. The app's own router module is not touched."""
    monkeypatch.setattr(settings, "algorithm", algorithm)
    spec = importlib.util.spec_from_file_location(
        "user_profile_preferences_router_probe", preferences_module.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("configured", "other"), [("HS384", "HS256"), ("HS256", "HS512")])
def test_token_check_uses_the_configured_algorithm(monkeypatch, configured, other):
    probe = _router_loaded_under(monkeypatch, configured)
    claims = {"sub": str(uuid.uuid4()), "role": "user"}

    def credentials(algorithm: str) -> HTTPAuthorizationCredentials:
        token = jwt.encode(claims, settings.secret_key, algorithm=algorithm)
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    assert probe.get_current_user_payload(credentials(configured)) == claims
    with pytest.raises(HTTPException) as refused:
        probe.get_current_user_payload(credentials(other))
    assert refused.value.status_code == 401
    assert refused.value.detail == "Could not validate credentials"


# --- the internal read's refusal ---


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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


_TOKEN = "test-internal-token"  # conftest.py's INTERNAL_API_TOKEN


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Internal-Token": ""},
        {"X-Internal-Token": "wrong"},
        {"X-Internal-Token": _TOKEN[:-1]},
        {"X-Internal-Token": _TOKEN + "x"},
        {"X-Internal-Token": _TOKEN.upper()},
        {"Authorization": f"Bearer {_TOKEN}"},
    ],
    ids=["missing", "empty", "wrong", "prefix", "longer", "other-case", "other-header"],
)
async def test_the_internal_read_refuses_without_the_token_and_creates_nothing(
    client, session_factory, headers
):
    user_id = uuid.uuid4()
    resp = await client.get(
        "/preferences/internal", params={"user_id": str(user_id)}, headers=headers
    )
    assert (resp.status_code, resp.json()) == (401, {"detail": "Invalid internal token"})
    async with session_factory() as session:
        assert (await session.execute(select(UserPreferences))).scalars().all() == []


async def test_the_internal_read_with_the_token_answers_and_creates_the_row(
    client, session_factory
):
    user_id = uuid.uuid4()
    resp = await client.get(
        "/preferences/internal",
        params={"user_id": str(user_id)},
        headers={"X-Internal-Token": _TOKEN},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {k: body[k] for k in ("user_id", "saved_filters", "page_sizes", "extras")} == {
        "user_id": str(user_id),
        "saved_filters": {},
        "page_sizes": {},
        "extras": {},
    }
    async with session_factory() as session:
        rows = (await session.execute(select(UserPreferences))).scalars().all()
    assert [row.user_id for row in rows] == [user_id]
