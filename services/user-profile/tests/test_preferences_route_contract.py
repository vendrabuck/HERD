"""Route contract of the user-profile service that the behavior tests did not reach.

- Each preferences route declares `PreferencesResponse` as its answer in the service's
  OpenAPI document (OPS-PREF-1). A route whose model is dropped still answers the same
  JSON, since `_answer` builds a `PreferencesResponse` itself, so the document is where
  the declaration shows.
- The service checks a bearer token with the configured `ALGORITHM` (IAM-JWT-5): a
  service started in a process of its own with `ALGORITHM=HS384` answers a request
  carrying an HS384 token and refuses HS256 and HS512 tokens signed with the same key.
- The internal read refuses every caller without the configured token with 401 and the
  exact body `{"detail": "Invalid internal token"}` (OPS-PREF-7), and creates nothing
  for a refused caller.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers import preferences as preferences_module
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._subprocess_probe import LIFESPAN, run_probe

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

_KEY = "5d0c" * 16  # a throwaway signing key of 64 bytes, long enough for HS512
_CONFIGURED = "HS384"

_ALGORITHM_PROBE = (
    LIFESPAN
    + f"""
import httpx
import jwt

import app.main

CLAIMS = {{"sub": "00000000-0000-4000-8000-0000000000a1", "role": "user"}}


async def send():
    transport = httpx.ASGITransport(app=app.main.app)
    answers = {{}}
    async with httpx.AsyncClient(transport=transport, base_url="http://probe") as client:
        for algorithm in ("HS384", "HS256", "HS512"):
            token = jwt.encode(CLAIMS, "{_KEY}", algorithm=algorithm)
            resp = await client.get(
                "/preferences", headers={{"Authorization": f"Bearer {{token}}"}}
            )
            answers[algorithm] = [resp.status_code, resp.json()]
    return answers


sent, error, answers = asyncio.run(run_lifespan(app.main.app, send))
report({{"sent": sent, "error": error, "answers": answers}})
"""
)


def test_token_check_uses_the_configured_algorithm(tmp_path):
    """IAM-JWT-5 as deployed: the service started with `ALGORITHM=HS384` (a value no
    default has) answers `GET /preferences` for a token signed with HS384 and refuses
    one signed with HS256 or HS512 under the same key with 401 and the generic body.
    The service runs in a process of its own (`tests/_subprocess_probe.py`) with a
    SQLite file database its own start creates, so the check holds wherever the
    service builds its token check."""
    result, _ = run_probe(
        _ALGORITHM_PROBE,
        {
            "ALGORITHM": _CONFIGURED,
            "SECRET_KEY": _KEY,
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
            "DB_SCHEMA": "",
        },
        tmp_path,
    )
    assert result["sent"] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert result["error"] is None
    refused = [401, {"detail": "Could not validate credentials"}]
    assert result["answers"]["HS256"] == refused
    assert result["answers"]["HS512"] == refused
    status, body = result["answers"][_CONFIGURED]
    assert status == 200, body
    assert body["user_id"] == "00000000-0000-4000-8000-0000000000a1"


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
