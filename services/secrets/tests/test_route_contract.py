"""Route contract of the secrets service that the behavior tests did not reach.

- Each route declares its success answer in the service's OpenAPI document: the status
  and the schema of the body (OPS-SECRET-32). A route whose `response_model` or
  `status_code` is dropped still answers the same JSON and status, since each handler
  builds its answer model or its `Response` itself, so the document is where the
  declaration shows. Every internal route documents the `X-Internal-Token` header,
  the two writes through their `require_internal_token` dependency.
- The service checks a user token with the configured `ALGORITHM` (IAM-JWT-5): the
  service is started in a process of its own (`tests/_subprocess_probe.py`) with
  `ALGORITHM` set, or unset for the default `HS256`, and a SQLite file for its
  database, and the list route answers a token signed with that algorithm and refuses
  one signed with another.
- Every route that names a secret answers an unknown one, and a caller without a grant
  on the two reads, with exactly `{"detail": "Secret not found"}` (OPS-SECRET-6,
  OPS-SECRET-8, OPS-SECRET-9, OPS-SECRET-11, OPS-SECRET-12, OPS-SECRET-23).
"""

import json
import uuid
from secrets import token_hex

import jwt
import pytest
from app import routers
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.routers import internal as internal_module
from app.routers import secrets as secrets_module
from app.services.keyring import bootstrap_keyring
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._subprocess_probe import LIFESPAN, run_probe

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


_ALGORITHM_PROBE = (
    LIFESPAN
    + """
import os

import httpx

import app.main


async def send():
    transport = httpx.ASGITransport(app=app.main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://probe") as client:
        answers = []
        for token in json.loads(os.environ["PROBE_TOKENS"]):
            resp = await client.get("/secrets", headers={"Authorization": "Bearer " + token})
            answers.append([resp.status_code, resp.json()])
        return answers


sent, error, answers = asyncio.run(run_lifespan(app.main.app, send))
report({"sent": sent, "error": error, "answers": answers})
"""
)


@pytest.mark.parametrize(
    ("configured", "accepted", "refused"),
    [("HS384", "HS384", "HS256"), (None, "HS256", "HS512")],
    ids=["HS384", "default"],
)
def test_token_check_uses_the_configured_algorithm(tmp_path, configured, accepted, refused):
    """An admin token signed with the configured algorithm lists the (empty) store; the
    same claims signed with another algorithm are the 401 of every refused token."""
    key = token_hex(32)
    claims = {"sub": str(uuid.uuid4()), "role": "admin"}
    tokens = [jwt.encode(claims, key, algorithm=alg) for alg in (accepted, refused)]
    result, _ = run_probe(
        _ALGORITHM_PROBE,
        {
            "ALGORITHM": configured,
            "SECRET_KEY": key,
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
            "DB_SCHEMA": "",
            "PROBE_TOKENS": json.dumps(tokens),
        },
        tmp_path,
    )
    assert result["error"] is None
    assert result["sent"] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert result["answers"] == [
        [200, []],
        [401, {"detail": "Could not validate credentials"}],
    ]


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


async def test_an_unknown_id_is_the_exact_404_on_the_internal_delete(client):
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": f"webhook-signing-key-{uuid.uuid4().hex[:8]}",
            "type": "token",
            "data": {"hmac_key": "k"},
            "managed_by": "integration",
        },
        headers=INTERNAL,
    )
    assert resp.status_code == 201, resp.text
    known = resp.json()["id"]
    resp = await client.delete(
        f"/internal/secrets/{uuid.uuid4()}",
        params={"managed_by": "integration"},
        headers=INTERNAL,
    )
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    # The managed secret, seeded beside it, is kept.
    resp = await client.get(f"/internal/secrets/{known}/value", headers=INTERNAL)
    assert resp.status_code == 200
    assert resp.json()["data"] == {"hmac_key": "k"}
