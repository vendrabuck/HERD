"""Route contract of the secrets service that the behavior tests did not reach.

- Each route declares its success answer in the service's OpenAPI document: the status
  and the schema of the body (OPS-SECRET-32). A route whose `response_model` or
  `status_code` is dropped still answers the same JSON and status, since each handler
  builds its answer model or its `Response` itself, so the document is where the
  declaration shows. Every internal route documents the `X-Internal-Token` header,
  the two writes through their `require_internal_token` dependency.
- The admin router builds its token check with the configured `ALGORITHM`
  (IAM-JWT-5), pinned by loading the router module again under a non-default
  algorithm.
- Every route that names a secret by id answers an unknown id, and a caller without a
  grant on the two reads, with exactly `{"detail": "Secret not found"}` (OPS-SECRET-6,
  OPS-SECRET-8, OPS-SECRET-9, OPS-SECRET-11, OPS-SECRET-12).
"""

import importlib.util
import uuid

import jwt
import pytest
from app import routers
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.routers import internal as internal_module
from app.routers import secrets as secrets_module
from app.services.keyring import bootstrap_keyring
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# --- declared answers ---


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


# Every route of the three routers, by method and path, to its success status and the
# schema its body declares (None: no body).
EXPECTED_SUCCESS = {
    ("POST", "/secrets"): ("201", _ref("SecretResponse")),
    ("GET", "/secrets"): ("200", {"type": "array", "items": _ref("SecretResponse")}),
    ("GET", "/secrets/{secret_id}"): ("200", _ref("SecretResponse")),
    ("GET", "/secrets/{secret_id}/value"): ("200", _ref("SecretValueResponse")),
    ("PUT", "/secrets/{secret_id}"): ("200", _ref("SecretResponse")),
    ("DELETE", "/secrets/{secret_id}"): ("204", None),
    ("POST", "/keys/rotate"): ("200", _ref("RotateResponse")),
    ("POST", "/internal/secrets"): ("201", _ref("SecretResponse")),
    ("DELETE", "/internal/secrets/{secret_id}"): ("204", None),
    ("GET", "/internal/secrets/{secret_id}/value"): ("200", _ref("InternalSecretValueResponse")),
    ("GET", "/internal/secrets/by-name/{name}/value"): (
        "200",
        _ref("InternalSecretValueResponse"),
    ),
}

# The properties each declared body schema names.
SCHEMA_PROPERTIES = {
    "SecretResponse": {
        "id",
        "name",
        "type",
        "description",
        "managed_by",
        "key_version",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    },
    "SecretValueResponse": {"id", "name", "data"},
    "InternalSecretValueResponse": {"id", "name", "data", "managed_by"},
    "RotateResponse": {"new_version", "reencrypted"},
}


def _openapi() -> dict:
    app.openapi_schema = None  # rebuild from the routes, not a cached copy
    return app.openapi()


def test_the_expected_table_names_every_route_of_the_routers():
    routes = {
        (method, route.path)
        for router in (secrets_module.router, secrets_module.keys_router, internal_module.router)
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert routes == set(EXPECTED_SUCCESS)


@pytest.mark.parametrize(("method", "path"), sorted(EXPECTED_SUCCESS), ids=str)
def test_each_route_declares_its_success_status_and_body(method, path):
    status, schema = EXPECTED_SUCCESS[(method, path)]
    responses = _openapi()["paths"][path][method.lower()]["responses"]
    assert set(responses) - {"422"} == {status}
    declared = responses[status].get("content", {}).get("application/json", {}).get("schema")
    if declared is not None:
        declared = {key: value for key, value in declared.items() if key != "title"}
    assert declared == schema


def test_each_declared_body_schema_names_its_fields():
    components = _openapi()["components"]["schemas"]
    for name, properties in SCHEMA_PROPERTIES.items():
        assert set(components[name]["properties"]) == properties, name


@pytest.mark.parametrize(
    ("method", "path"),
    sorted(key for key in EXPECTED_SUCCESS if key[1].startswith("/internal/")),
    ids=str,
)
def test_each_internal_route_documents_the_token_header(method, path):
    operation = _openapi()["paths"][path][method.lower()]
    headers = [p["name"] for p in operation.get("parameters", []) if p["in"] == "header"]
    assert headers == ["x-internal-token"]


# --- the token check uses the configured algorithm ---


def _router_loaded_under(monkeypatch, algorithm: str):
    """Run `app/routers/secrets.py` again, as a module of its own, with
    `settings.algorithm` set, so its module-level `make_auth_dependencies` call reads
    that value. The app's own router module is not touched."""
    monkeypatch.setattr(settings, "algorithm", algorithm)
    spec = importlib.util.spec_from_file_location("secrets_router_probe", secrets_module.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("configured", "other"), [("HS384", "HS256"), ("HS256", "HS512")])
def test_token_check_uses_the_configured_algorithm(monkeypatch, configured, other):
    probe = _router_loaded_under(monkeypatch, configured)
    claims = {"sub": str(uuid.uuid4()), "role": "admin"}

    def credentials(algorithm: str) -> HTTPAuthorizationCredentials:
        token = jwt.encode(claims, settings.secret_key, algorithm=algorithm)
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    assert probe.get_current_user_payload(credentials(configured)) == claims
    with pytest.raises(HTTPException) as refused:
        probe.get_current_user_payload(credentials(other))
    assert refused.value.status_code == 401
    assert refused.value.detail == "Could not validate credentials"


# --- the 404 of a secret the caller may not see ---

NOT_FOUND = {"detail": "Secret not found"}
INTERNAL = {"X-Internal-Token": "test-token"}  # conftest.py's INTERNAL_API_TOKEN


def _auth(role: str) -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": role}, settings.secret_key, algorithm="HS256"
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

    async def _no_references(secret_id):
        return []

    monkeypatch.setattr(routers.secrets, "find_hypervisors_referencing_secret", _no_references)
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


async def _create(client) -> str:
    resp = await client.post(
        "/secrets",
        json={"name": f"contract-{uuid.uuid4().hex[:8]}", "data": {"k": "v"}},
        headers=_auth("admin"),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "", None),
        ("GET", "/value", None),
        ("PUT", "", {"description": "x"}),
        ("DELETE", "", None),
    ],
    ids=["get", "reveal", "put", "delete"],
)
async def test_an_unknown_id_is_the_exact_404_on_every_admin_route(client, method, suffix, body):
    known = await _create(client)
    resp = await client.request(
        method, f"/secrets/{uuid.uuid4()}{suffix}", json=body, headers=_auth("admin")
    )
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    # The known secret, seeded beside it, is untouched.
    resp = await client.get(f"/secrets/{known}", headers=_auth("admin"))
    assert resp.status_code == 200
    assert resp.json()["description"] is None


@pytest.mark.parametrize("suffix", ["", "/value"], ids=["get", "reveal"])
async def test_a_caller_without_a_grant_gets_the_exact_404_on_both_reads(
    client, monkeypatch, suffix
):
    secret_id = await _create(client)

    async def no_grant(payload, secret_id, permission, authorization):
        return False

    monkeypatch.setattr(routers.secrets, "_has_grant", no_grant)
    resp = await client.get(f"/secrets/{secret_id}{suffix}", headers=_auth("user"))
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)


@pytest.mark.parametrize(
    "path",
    ["/internal/secrets/{id}/value", "/internal/secrets/by-name/{name}/value"],
    ids=["by-id", "by-name"],
)
async def test_an_unknown_secret_is_the_exact_404_on_both_internal_reveals(client, path):
    await _create(client)
    resp = await client.get(
        path.format(id=uuid.uuid4(), name=f"absent-{uuid.uuid4().hex[:8]}"), headers=INTERNAL
    )
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
