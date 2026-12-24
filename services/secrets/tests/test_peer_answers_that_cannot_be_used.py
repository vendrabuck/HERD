"""What secrets answers when another service's 200 cannot be used (issue #2256).

Two reads: the ACL service's list of the secrets a caller may see (OPS-SECRET-5: an
unusable body lists none), and inventory's list of the hypervisors that reference a
secret (OPS-SECRET-14: an unusable body refuses the delete with the worded 503 and
deletes nothing). Neither is ever a 500, and nothing of the body reaches an answer or a
log line.
"""

import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.routers.secrets import _granted_secret_ids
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

MARKER = "peer-body-marker-8a3f"
INTERNAL = {"X-Internal-Token": "test-token"}  # conftest.py's INTERNAL_API_TOKEN
ID = "abcdef01-2345-4678-9abc-def012345678"
NUMBER = int("1" * 32)  # a JSON integer whose text `uuid.UUID` reads


def _nested_past_the_parser() -> bytes:
    """An array nested at twice the first doubled depth `json.loads` refuses here, found
    in the thread the product parses in (docs/specs/TESTING.md, issue #1487)."""
    depth = 1_000
    while depth < 2_048_000:
        try:
            json.loads(b"[" * depth + b"]" * depth)
        except RecursionError:
            return b"[" * (2 * depth) + b"]" * (2 * depth)
        depth *= 2
    raise AssertionError("json.loads parsed every depth tried")


def _unusable(field: str, other: dict) -> dict[str, tuple[object, str]]:
    """Every unusable body of a list whose items are named by `field`, with the reader's
    fixed reason. A body of None is the one nested past the parser; `@` is the id of the
    secret the test asks about."""
    good = {field: "@", **other}
    return {
        "not_json": (f"<html>{MARKER}</html>".encode(), "not_json"),
        "empty": (b"", "not_json"),
        "too_deep": (None, "too_deep"),
        "null": (b"null", "wrong_type"),
        "empty_object": ({}, "wrong_type"),
        "object": ({"items": [good]}, "wrong_type"),
        "one_item_not_in_a_list": (good, "wrong_type"),
        "text": ("@", "wrong_type"),
        "empty_text": ("", "wrong_type"),
        "number": (NUMBER, "wrong_type"),
        "true": (b"true", "wrong_type"),
        "false": (b"false", "wrong_type"),
        "items_not_objects": (["@"], "wrong_field"),
        "id_missing": ([{"note": MARKER, **other}], "wrong_field"),
        "id_null": ([{**good, field: None}], "wrong_field"),
        "id_a_number": ([{**good, field: NUMBER}], "wrong_field"),
        "id_a_list": ([{**good, field: ["@"]}], "wrong_field"),
        "id_not_a_uuid": ([{**good, field: MARKER}], "wrong_field"),
        "id_in_another_spelling": ([{**good, field: ID.upper()}], "wrong_field"),
        "one_good_one_bad": ([good, {**good, field: 5}], "wrong_field"),
    }


GRANTS = _unusable("resource_id", {})
REFERENCES = {
    **_unusable("id", {"name": "Proxmox A"}),
    "name_missing": ([{"id": "@"}], "wrong_field"),
    "name_a_number": ([{"id": "@", "name": 5}], "wrong_field"),
}


def _content(body: object, secret_id: str = ID) -> bytes:
    if body is None:
        return _nested_past_the_parser()
    if isinstance(body, bytes):
        return body
    return json.dumps(body).replace('"@"', json.dumps(secret_id)).encode()


@contextlib.asynccontextmanager
async def _peer_answers(content: bytes) -> AsyncIterator[list[str]]:
    """Every call answered 200 with `content`; yields the paths asked."""
    asked: list[str] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, content=content)

    async with internal_client_lifespan(transport=httpx.MockTransport(_answer)):
        yield asked


def _nothing_of_the_body_is_logged(caplog) -> None:
    assert MARKER not in caplog.text + repr([vars(r) for r in caplog.records])


@pytest.mark.parametrize(("body", "reason"), GRANTS.values(), ids=GRANTS)
async def test_a_grant_list_that_cannot_be_used_names_no_secret(body, reason, caplog):
    caplog.set_level(logging.DEBUG)
    async with _peer_answers(_content(body)):
        assert await _granted_secret_ids("user-1", "view", "Bearer x") == set()
    [line] = [r for r in caplog.records if r.name == "app.routers.secrets"]
    assert (line.getMessage(), line.reason) == ("acl_resources_unusable", reason)
    _nothing_of_the_body_is_logged(caplog)


@pytest.mark.parametrize(("body", "reason"), REFERENCES.values(), ids=REFERENCES)
async def test_a_reference_list_that_cannot_be_used_is_the_503(body, reason, caplog):
    caplog.set_level(logging.DEBUG)
    async with _peer_answers(_content(body)):
        with pytest.raises(HTTPException) as refused:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert (refused.value.status_code, refused.value.detail) == (503, UPSTREAM_ERROR_DETAIL)
    [line] = [r for r in caplog.records if r.name == "app.services.inventory_guard"]
    assert line.levelname == "ERROR"
    assert line.getMessage().endswith(f"({reason})")
    _nothing_of_the_body_is_logged(caplog)


# Through the routes -------------------------------------------------------------------


def _headers(role: str) -> dict:
    claims = {"sub": str(uuid.uuid4()), "role": role}
    token = jwt.encode(claims, settings.secret_key, algorithm="HS256")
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
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def _db():
        async with sessions() as session:
            yield session

    async with sessions() as session:
        keyring = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    monkeypatch.setattr(app.state, "keyring", keyring, raising=False)
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    app.dependency_overrides[get_db] = _db
    # A status the app answers, a 500 included, is what these tests see.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


async def _admin_secret(client: AsyncClient) -> str:
    body = {"name": "kept", "data": {"k": "v"}}
    resp = await client.post("/secrets", json=body, headers=_headers("admin"))
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _managed_secret(client: AsyncClient) -> str:
    body = {
        "name": "webhook-signing-key-kept",
        "type": "token",
        "data": {"hmac_key": "k"},
        "managed_by": "integration",
    }
    resp = await client.post("/internal/secrets", json=body, headers=INTERNAL)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.parametrize("body", [b for b, _ in GRANTS.values()], ids=GRANTS)
async def test_a_non_admins_list_shows_nothing_from_such_a_body(client, body):
    secret_id = await _admin_secret(client)
    async with _peer_answers(_content(body, secret_id)) as asked:
        resp = await client.get("/secrets", headers=_headers("user"))
    assert asked == ["/resources", "/resources"]
    assert (resp.status_code, resp.json()) == (200, [])


async def test_a_non_admins_list_shows_the_secret_a_usable_body_names(client):
    """The control: the same secret, named by the body ACL really sends."""
    secret_id = await _admin_secret(client)
    async with _peer_answers(_content([{"resource_id": "@"}], secret_id)):
        resp = await client.get("/secrets", headers=_headers("user"))
    assert [row["id"] for row in resp.json()] == [secret_id]


async def _admin_delete(client: AsyncClient, secret_id: str) -> httpx.Response:
    return await client.delete(f"/secrets/{secret_id}", headers=_headers("admin"))


async def _internal_delete(client: AsyncClient, secret_id: str) -> httpx.Response:
    return await client.delete(
        f"/internal/secrets/{secret_id}", params={"managed_by": "integration"}, headers=INTERNAL
    )


DELETES = {
    "admin": (_admin_secret, _admin_delete),
    "internal": (_managed_secret, _internal_delete),
}


@pytest.mark.parametrize(("create", "delete"), DELETES.values(), ids=DELETES)
@pytest.mark.parametrize("body", [b for b, _ in REFERENCES.values()], ids=REFERENCES)
async def test_neither_delete_removes_a_secret_on_such_a_body(client, create, delete, body):
    secret_id = await create(client)
    async with _peer_answers(_content(body)) as asked:
        resp = await delete(client, secret_id)
    assert asked == [f"/hypervisors/by-secret/{secret_id}/internal"]
    assert (resp.status_code, resp.json()) == (503, {"detail": UPSTREAM_ERROR_DETAIL})
    kept = await client.get(f"/secrets/{secret_id}", headers=_headers("admin"))
    assert kept.status_code == 200


@pytest.mark.parametrize(("create", "delete"), DELETES.values(), ids=DELETES)
async def test_either_delete_goes_through_on_the_empty_list(client, create, delete):
    """The control: inventory's honest "no hypervisor" deletes the secret."""
    secret_id = await create(client)
    async with _peer_answers(b"[]"):
        assert (await delete(client, secret_id)).status_code == 204
    gone = await client.get(f"/secrets/{secret_id}", headers=_headers("admin"))
    assert gone.status_code == 404
