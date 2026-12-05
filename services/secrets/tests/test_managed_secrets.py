"""Secrets a service manages (issue #1650, OPS-SECRET-20 to OPS-SECRET-24).

The invariant: a secret whose `managed_by` is set is changed or removed only
through the internal-token routes. Every admin route that reveals, replaces, or
deletes a secret refuses it with the fixed 409 and changes nothing; the list and the
metadata read show it with its `managed_by`.

The space is enumerated, not sampled:

- `ROUTE_DECISIONS` classifies EVERY route the app serves, and
  `test_every_route_of_the_app_is_classified` walks the app's routes themselves (a
  route left out of the OpenAPI document included) and fails on a route it does not
  name, so a future route that touches a secret is either refused for managed rows
  (and then walked by the refusal tests below) or allowed by a decision written here;
- every refused route is called by every caller that may call it (admin,
  superadmin, and for the reveal a holder of a `manage` grant), on a row managed by
  each known service and on one whose manager is unknown, and the row is read back
  byte for byte;
- the same routes on an unmanaged row still succeed, so the refusal is keyed on
  `managed_by` and nothing else;
- the internal create accepts only its manager's shape (`MANAGED_SECRET_SHAPES`),
  and the admin create refuses every name a manager's prefix starts.

In-memory SQLite and the ASGI client, as test_api.py; the ACL and the inventory
reference check are faked per test.
"""

import logging
import uuid

import jwt
import pytest
from app import routers
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Secret
from app.routers.internal import InternalTokenFirstRoute
from app.schemas.secret import NAME_NUL_REFUSAL
from app.services.keyring import bootstrap_keyring
from app.services.managed import (
    MANAGED_DATA_REFUSAL,
    MANAGED_NAME_REFUSAL,
    MANAGED_SECRET_DETAILS,
    MANAGED_SECRET_FALLBACK_DETAIL,
    MANAGED_SECRET_SHAPES,
    MANAGED_TYPE_REFUSAL,
    MANAGING_SERVICES,
    NOT_MANAGED_BY_CALLER_DETAIL,
    RESERVED_NAME_PREFIXES,
    RESERVED_NAME_REFUSAL,
    managed_secret_detail,
)
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.routing import APIRoute, iter_route_contexts
from herd_common.validation_errors import body_too_large_error
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.responses import JSONResponse
from starlette.routing import Route

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
TOKEN = {"X-Internal-Token": "test-token"}
KEY_DATA = {"hmac_key": "managed-key-canary-1650"}
CREDENTIAL = {"username": "svc", "password": "admin-credential-canary-1650"}
INTEGRATION_DETAIL = (
    "This secret is managed by the integration service; it can be changed or removed "
    "only through that service"
)

# Every route the secrets app serves, and what it does with a managed secret.
REFUSED = "refused with the managed 409, nothing changed"
ROUTE_DECISIONS: dict[tuple[str, str], str] = {
    ("GET", "/secrets/{secret_id}/value"): REFUSED,
    ("PUT", "/secrets/{secret_id}"): REFUSED,
    ("DELETE", "/secrets/{secret_id}"): REFUSED,
    ("GET", "/secrets"): "listed, with managed_by, so an admin sees the row exists",
    ("GET", "/secrets/{secret_id}"): "metadata only, with managed_by",
    ("POST", "/secrets"): "creates an unmanaged secret; a managed_by in the body is ignored",
    ("POST", "/keys/rotate"): (
        "re-encrypts every secret, managed ones included; the plaintext and the "
        "manager's reads are unchanged"
    ),
    ("GET", "/internal/secrets/{secret_id}/value"): "internal token; answers managed_by",
    ("GET", "/internal/secrets/by-name/{name}/value"): "internal token; answers managed_by",
    ("POST", "/internal/secrets"): "internal token; the only way a managed secret is created",
    ("DELETE", "/internal/secrets/{secret_id}"): (
        "internal token; removes a secret only for the service that manages it"
    ),
    ("GET", "/health"): "touches no secret",
    ("GET", "/version"): "touches no secret",
}
REFUSED_ROUTES = sorted(route for route, decision in ROUTE_DECISIONS.items() if decision == REFUSED)


def _token(role: str = "admin") -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": role}, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client():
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
        app.state.keyring = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.factory = factory
        yield c
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture(autouse=True)
def references(monkeypatch):
    """The inventory reference check, faked for both deletes: `found` is what it
    reports, `seen` the ids it was asked about. A test sets `error` to make it fail
    closed with 503, as the real check does when inventory cannot answer."""
    state: dict = {"found": [], "seen": [], "error": None}

    async def _check(secret_id):
        state["seen"].append(secret_id)
        if state["error"] is not None:
            raise state["error"]
        return state["found"]

    monkeypatch.setattr(routers.secrets, "find_hypervisors_referencing_secret", _check)
    monkeypatch.setattr(routers.internal, "find_hypervisors_referencing_secret", _check)
    return state


def _grants(monkeypatch, *, view: bool, manage: bool) -> None:
    async def fake_has_grant(payload, secret_id, permission, authorization):
        return {"view": view, "manage": manage}[permission]

    monkeypatch.setattr(routers.secrets, "_has_grant", fake_has_grant)


async def _create_managed(client, name: str | None = None, managed_by: str = "integration"):
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": name or f"webhook-signing-key-{uuid.uuid4()}",
            "type": "token",
            "description": "a managed key",
            "data": KEY_DATA,
            "managed_by": managed_by,
        },
        headers=TOKEN,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_unmanaged(client, name: str = "pve-root") -> dict:
    resp = await client.post(
        "/secrets",
        json={"name": name, "type": "password", "data": CREDENTIAL},
        headers=_token(),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _set_manager(client, secret_id: str, managed_by: str | None) -> None:
    async with client.factory() as session:
        row = await session.get(Secret, uuid.UUID(secret_id))
        row.managed_by = managed_by
        await session.commit()


async def _row(client, secret_id: str) -> tuple | None:
    """Every stored column of the row, or None when it is gone."""
    async with client.factory() as session:
        row = await session.get(Secret, uuid.UUID(secret_id))
        if row is None:
            return None
        return tuple(getattr(row, c.key) for c in Secret.__table__.columns)


async def _call(client, route: tuple[str, str], secret_id: str, headers: dict):
    method, path = route
    url = path.replace("{secret_id}", secret_id)
    if method == "PUT":
        return await client.put(
            url,
            json={"type": "generic", "description": "replaced", "data": {"hmac_key": "x"}},
            headers=headers,
        )
    return await client.request(method, url, headers=headers)


# --- the route table ------------------------------------------------------------


def _docs_paths(application: FastAPI) -> set[str]:
    return {
        application.openapi_url,
        application.docs_url,
        application.swagger_ui_oauth2_redirect_url,
        application.redoc_url,
    }


# The methods the framework's own docs routes answer (FastAPI adds HEAD to a GET).
_DOCS_ROUTE_METHODS = {"GET", "HEAD"}


def _is_internal(path: str) -> bool:
    return path == "/internal" or path.startswith("/internal/")


def _served_and_unclassifiable(application: FastAPI) -> tuple[set[tuple[str, str]], list[str]]:
    """Every (method, path) the app serves, read from the routes registered on it at
    import through FastAPI's `iter_route_contexts` (which descends into every
    included router), and the routes that cannot be classified at all: anything but
    an `APIRoute` (a mount, a plain route) that is not one of the framework's own
    docs routes (a plain route at a docs path, with the docs route's own methods),
    an `APIRoute` left out of the OpenAPI document, and a route under `/internal`
    that is not an `InternalTokenFirstRoute` (it would validate the request before
    the token is checked)."""
    served: set[tuple[str, str]] = set()
    unclassifiable: list[str] = []
    for route in iter_route_contexts(application.routes):
        original = route.original_route
        if (
            type(original) is Route
            and route.path in _docs_paths(application)
            and original.methods == _DOCS_ROUTE_METHODS
        ):
            continue
        if not isinstance(original, APIRoute):
            unclassifiable.append(f"{type(original).__name__} {route.path}")
            continue
        if not route.include_in_schema:
            unclassifiable.append(f"hidden {sorted(route.methods)} {route.path}")
        if _is_internal(route.path) and not isinstance(original, InternalTokenFirstRoute):
            unclassifiable.append(f"not token-first {sorted(route.methods)} {route.path}")
        served |= {(method, route.path) for method in route.methods}
    return served, unclassifiable


def test_every_route_of_the_app_is_classified():
    """Walks the routes registered on the app at import, not only its OpenAPI
    document, so a route declared with `include_in_schema=False`, on the app or on
    any router it includes, fails here as well as an unnamed one, and so does a
    route under `/internal` served by any route class but `InternalTokenFirstRoute`.
    A route added later (in the lifespan) is not seen."""
    served, unclassifiable = _served_and_unclassifiable(app)
    assert unclassifiable == []
    assert served == set(ROUTE_DECISIONS)
    # The contract snapshot's surface agrees.
    documented = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }
    assert documented == set(ROUTE_DECISIONS)


@pytest.mark.parametrize(
    "hidden_on", ["app", "included-router"], ids=["on-the-app", "on-an-included-router"]
)
def test_the_route_walk_sees_a_route_left_out_of_the_schema(hidden_on):
    """The walk itself, on a copy of the app's shape: a hidden route, on the app or
    on a fourth router, is reported."""
    probe = FastAPI()
    probe.include_router(routers.secrets.router)
    if hidden_on == "app":

        @probe.get("/x/{secret_id}", include_in_schema=False)
        async def _hidden(secret_id: str):
            return {}

    else:
        extra = APIRouter(prefix="/admin-extra/secrets")

        @extra.delete("/{secret_id}", include_in_schema=False)
        async def _hidden(secret_id: str):
            return {}

        probe.include_router(extra)
    served, unclassifiable = _served_and_unclassifiable(probe)
    assert len(unclassifiable) == 1
    assert unclassifiable[0].startswith("hidden")
    assert ("GET", "/x/{secret_id}") in served or (
        "DELETE",
        "/admin-extra/secrets/{secret_id}",
    ) in served


@pytest.mark.parametrize(
    "added_on", ["app", "another-router"], ids=["on-the-app", "on-another-router"]
)
def test_the_route_walk_sees_an_internal_route_that_does_not_check_the_token_first(added_on):
    """The secrets app's internal router passes the walk; an internal route on the
    app itself, or on another router, is reported, since its route class would
    validate the path before the token is checked."""
    probe = FastAPI()
    probe.include_router(routers.internal.router)
    assert _served_and_unclassifiable(probe)[1] == []
    if added_on == "app":

        @probe.get("/internal/secrets/{secret_id}/other")
        async def _plain(secret_id: uuid.UUID):
            return {}

    else:
        extra = APIRouter(prefix="/internal/extra")

        @extra.delete("/{secret_id}")
        async def _plain(secret_id: uuid.UUID):
            return {}

        probe.include_router(extra)
    unclassifiable = _served_and_unclassifiable(probe)[1]
    assert len(unclassifiable) == 1
    assert unclassifiable[0].startswith("not token-first")


@pytest.mark.parametrize(
    ("docs_route", "methods"),
    [
        ("docs_url", ["POST"]),
        ("openapi_url", ["DELETE"]),
        ("redoc_url", ["PUT"]),
        ("swagger_ui_oauth2_redirect_url", ["GET", "POST"]),
    ],
    ids=["post-docs", "delete-openapi", "put-redoc", "get-and-post-redirect"],
)
def test_the_route_walk_sees_a_plain_route_at_a_docs_path_with_another_method(docs_route, methods):
    """Only the framework's own docs routes (their path with GET and HEAD) are
    skipped: a plain route at the same path with another method, or with GET and
    another, is reported."""
    probe = FastAPI()
    assert _served_and_unclassifiable(probe) == (set(), [])
    path = getattr(probe, docs_route)

    async def _plain(request):
        return JSONResponse({})

    probe.add_route(path, _plain, methods=methods)
    assert _served_and_unclassifiable(probe)[1] == [f"Route {path}"]


def test_every_admin_route_that_takes_a_secret_id_and_is_not_a_read_is_refused():
    """A route under /secrets or /keys that names a secret by id and writes or
    reveals it is in the refused set; the metadata read is the only allowed one."""
    by_id = {
        (method, path)
        for method, path in ROUTE_DECISIONS
        if path.startswith("/secrets/") and "{secret_id}" in path
    }
    assert by_id - set(REFUSED_ROUTES) == {("GET", "/secrets/{secret_id}")}


def test_the_manager_list_and_the_details_agree():
    assert MANAGING_SERVICES == ("integration",)
    assert set(MANAGED_SECRET_DETAILS) == set(MANAGING_SERVICES)
    assert set(MANAGED_SECRET_SHAPES) == set(MANAGING_SERVICES)
    assert RESERVED_NAME_PREFIXES == ("webhook-signing-key-",)
    assert managed_secret_detail("integration") == INTEGRATION_DETAIL
    assert managed_secret_detail("not-a-service") == MANAGED_SECRET_FALLBACK_DETAIL


# --- the refusals ---------------------------------------------------------------

# A manager of each known name, and one the list does not know (the fallback).
MANAGERS = [*MANAGING_SERVICES, "hand-written-manager"]


@pytest.mark.parametrize("managed_by", MANAGERS)
@pytest.mark.parametrize("role", ["admin", "superadmin"])
@pytest.mark.parametrize("route", REFUSED_ROUTES, ids=[" ".join(r) for r in REFUSED_ROUTES])
async def test_an_admin_route_refuses_a_managed_secret_and_changes_nothing(
    client, references, route, role, managed_by
):
    created = await _create_managed(client)
    await _set_manager(client, created["id"], managed_by)
    before = await _row(client, created["id"])

    resp = await _call(client, route, created["id"], _token(role))

    assert resp.status_code == 409, resp.text
    assert resp.json() == {"detail": managed_secret_detail(managed_by)}
    assert KEY_DATA["hmac_key"] not in resp.text
    assert await _row(client, created["id"]) == before
    # The refused delete asked inventory nothing.
    assert references["seen"] == []
    # The manager still reads its value.
    value = await client.get(f"/internal/secrets/{created['id']}/value", headers=TOKEN)
    assert value.status_code == 200
    assert value.json()["data"] == KEY_DATA


async def test_a_manage_grant_holder_is_refused_the_reveal_of_a_managed_secret(client, monkeypatch):
    created = await _create_managed(client)
    _grants(monkeypatch, view=False, manage=True)
    resp = await client.get(f"/secrets/{created['id']}/value", headers=_token("user"))
    assert resp.status_code == 409
    assert resp.json() == {"detail": INTEGRATION_DETAIL}


@pytest.mark.parametrize(
    ("view", "status", "detail"),
    [(False, 404, "Secret not found"), (True, 403, "manage permission required")],
    ids=["no-grant", "view-only"],
)
async def test_a_caller_without_manage_learns_no_more_about_a_managed_secret(
    client, monkeypatch, view, status, detail
):
    """The grant check comes first: a managed row answers a caller without
    `manage` exactly as an unmanaged one does (OPS-SECRET-8)."""
    created = await _create_managed(client)
    _grants(monkeypatch, view=view, manage=False)
    resp = await client.get(f"/secrets/{created['id']}/value", headers=_token("user"))
    assert resp.status_code == status
    assert resp.json() == {"detail": detail}


@pytest.mark.parametrize("route", REFUSED_ROUTES, ids=[" ".join(r) for r in REFUSED_ROUTES])
async def test_the_same_routes_still_work_on_an_unmanaged_secret(client, route):
    created = await _create_unmanaged(client)
    resp = await _call(client, route, created["id"], _token())
    assert resp.status_code in (200, 204), resp.text


# --- what an admin still sees ---------------------------------------------------


async def test_the_list_and_the_metadata_read_show_a_managed_secret_as_managed(client):
    managed = await _create_managed(client, name="webhook-signing-key-a")
    unmanaged = await _create_unmanaged(client, name="pve-root")
    listed = await client.get("/secrets", headers=_token())
    assert [(s["name"], s["managed_by"]) for s in listed.json()] == [
        ("pve-root", None),
        ("webhook-signing-key-a", "integration"),
    ]
    for created, manager in ((managed, "integration"), (unmanaged, None)):
        meta = await client.get(f"/secrets/{created['id']}", headers=_token())
        assert meta.status_code == 200
        assert meta.json()["managed_by"] == manager
        assert "data" not in meta.json()


async def test_an_admin_cannot_mark_a_secret_managed(client):
    """`managed_by` is not a field of the admin create or update: sent anyway, it is
    ignored and the secret stays unmanaged (and so stays revealable)."""
    resp = await client.post(
        "/secrets",
        json={"name": "sneaky", "data": CREDENTIAL, "managed_by": "integration"},
        headers=_token(),
    )
    assert resp.status_code == 201
    assert resp.json()["managed_by"] is None
    put = await client.put(
        f"/secrets/{resp.json()['id']}", json={"managed_by": "integration"}, headers=_token()
    )
    assert put.status_code == 200
    assert put.json()["managed_by"] is None


async def test_rotation_reencrypts_a_managed_secret_and_its_manager_still_reads_it(client):
    created = await _create_managed(client)
    rotate = await client.post("/keys/rotate", headers=_token())
    assert rotate.json() == {"new_version": 2, "reencrypted": 1}
    value = await client.get(f"/internal/secrets/{created['id']}/value", headers=TOKEN)
    assert value.json()["data"] == KEY_DATA
    meta = await client.get(f"/secrets/{created['id']}", headers=_token())
    assert (meta.json()["key_version"], meta.json()["managed_by"]) == (2, "integration")


# --- the internal create ----------------------------------------------------------


async def test_internal_create_stores_a_managed_secret(client):
    created = await _create_managed(client, name="webhook-signing-key-b")
    assert created["managed_by"] == "integration"
    assert created["created_by"] is None
    assert "data" not in created
    assert KEY_DATA["hmac_key"] not in str(created)
    for path in (
        f"/internal/secrets/{created['id']}/value",
        "/internal/secrets/by-name/webhook-signing-key-b/value",
    ):
        value = await client.get(path, headers=TOKEN)
        assert value.status_code == 200
        assert value.json() == {
            "id": created["id"],
            "name": "webhook-signing-key-b",
            "data": KEY_DATA,
            "managed_by": "integration",
        }


async def test_internal_reveals_answer_null_for_an_unmanaged_secret(client):
    created = await _create_unmanaged(client)
    for path in (
        f"/internal/secrets/{created['id']}/value",
        "/internal/secrets/by-name/pve-root/value",
    ):
        value = await client.get(path, headers=TOKEN)
        assert value.json()["managed_by"] is None
        assert value.json()["data"] == CREDENTIAL


TOKEN_FAILURES = [
    ({}, "missing"),
    ({"X-Internal-Token": ""}, "empty"),
    ({"X-Internal-Token": "wrong"}, "wrong"),
]


@pytest.mark.parametrize(
    "headers", [h for h, _ in TOKEN_FAILURES], ids=[i for _, i in TOKEN_FAILURES]
)
@pytest.mark.parametrize(
    "body",
    [
        {"name": "n", "data": KEY_DATA, "managed_by": "integration"},
        {"name": "n", "data": KEY_DATA, "managed_by": "not-a-service"},
        {},
    ],
    ids=["valid-body", "bad-manager", "empty-body"],
)
async def test_internal_create_without_the_token_is_403_before_the_body_is_read(
    client, headers, body
):
    resp = await client.post("/internal/secrets", json=body, headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}
    listed = await client.get("/secrets", headers=_token())
    assert listed.json() == []


@pytest.mark.parametrize(
    "managed_by",
    ["not-a-service", "", "Integration", " integration", None, 7, ["integration"]],
    ids=["unknown", "empty", "case", "space", "null", "number", "list"],
)
async def test_internal_create_accepts_only_a_listed_manager_and_never_echoes_it(
    client, managed_by
):
    resp = await client.post(
        "/internal/secrets",
        json={"name": "n", "data": KEY_DATA, "managed_by": managed_by},
        headers=TOKEN,
    )
    assert resp.status_code == 422
    for item in resp.json()["detail"]:
        assert set(item) == {"type", "loc", "msg"}
    assert KEY_DATA["hmac_key"] not in resp.text
    if isinstance(managed_by, str) and managed_by.strip():
        assert managed_by not in resp.text.replace("'integration'", "")
    listed = await client.get("/secrets", headers=_token())
    assert listed.json() == []


async def test_internal_create_without_a_manager_is_422(client):
    resp = await client.post(
        "/internal/secrets", json={"name": "n", "data": KEY_DATA}, headers=TOKEN
    )
    assert resp.status_code == 422
    assert ["body", "managed_by"] in [item["loc"] for item in resp.json()["detail"]]


@pytest.mark.parametrize("existing", ["unmanaged", "managed"])
async def test_internal_create_on_a_taken_name_is_409_and_neither_overwrites_nor_adopts(
    client, existing
):
    """The unmanaged row with a reserved name stands for one left by hand or from
    before migration 0003 ran; the admin create can no longer make one."""
    name = "webhook-signing-key-taken"
    created = await _create_managed(client, name=name)
    if existing == "unmanaged":
        await _set_manager(client, created["id"], None)
    before = await _row(client, created["id"])
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": name,
            "type": "token",
            "data": {"hmac_key": "other"},
            "managed_by": "integration",
        },
        headers=TOKEN,
    )
    assert resp.status_code == 409
    assert resp.json() == {"detail": "A secret with this name already exists"}
    assert await _row(client, created["id"]) == before


# The integration service's shape: a name with the prefix, type `token`, and data
# with exactly the key `hmac_key`.
_SHAPE = {"type": "token", "data": {"hmac_key": "k"}, "managed_by": "integration"}


@pytest.mark.parametrize(
    "name",
    ["webhook-signing-key-00000000-0000-4000-8000-000000000001", "webhook-signing-key-"],
    ids=["prefix-and-id", "prefix-alone"],
)
async def test_internal_create_accepts_a_name_that_starts_with_the_managers_prefix(client, name):
    resp = await client.post("/internal/secrets", json={**_SHAPE, "name": name}, headers=TOKEN)
    assert resp.status_code == 201, resp.text
    assert resp.json()["name"] == name


async def _assert_refused_unstored(client, resp, msg: str | None, *echo: str) -> None:
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    for item in detail:
        assert set(item) == {"type", "loc", "msg"}
    if msg is not None:
        assert detail == [{"type": "value_error", "loc": ["body"], "msg": f"Value error, {msg}"}]
    for text in echo:
        assert text not in resp.text
    assert (await client.get("/secrets", headers=_token())).json() == []


@pytest.mark.parametrize(
    ("name", "msg"),
    [
        ("signing-key-canary-1", MANAGED_NAME_REFUSAL),
        ("lab-webhook-signing-key-canary-2", MANAGED_NAME_REFUSAL),
        ("Webhook-signing-key-canary-3", MANAGED_NAME_REFUSAL),
        ("WEBHOOK-SIGNING-KEY-canary-4", MANAGED_NAME_REFUSAL),
        ("webhook_signing_key_canary-5", MANAGED_NAME_REFUSAL),
        ("webhook-signing-key", MANAGED_NAME_REFUSAL),
        ("", None),
    ],
    ids=[
        "no-prefix",
        "prefix-in-the-middle",
        "case",
        "upper-case",
        "underscores",
        "short",
        "empty",
    ],
)
async def test_internal_create_refuses_a_name_without_the_managers_prefix(client, name, msg):
    resp = await client.post("/internal/secrets", json={**_SHAPE, "name": name}, headers=TOKEN)
    await _assert_refused_unstored(client, resp, msg, *([name] if name else []))


@pytest.mark.parametrize(
    "name",
    ["webhook-signing-key-a\x00b", "webhook-signing-key-\x00", "\x00webhook-signing-key-c"],
    ids=["inside", "after-the-prefix", "before-the-prefix"],
)
async def test_internal_create_refuses_a_nul_in_the_name(client, name):
    """The name is checked before the shape: one item at the name, the fixed text."""
    resp = await client.post("/internal/secrets", json={**_SHAPE, "name": name}, headers=TOKEN)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": [
            {
                "type": "value_error",
                "loc": ["body", "name"],
                "msg": f"Value error, {NAME_NUL_REFUSAL}",
            }
        ]
    }
    assert (await client.get("/secrets", headers=_token())).json() == []


@pytest.mark.parametrize("secret_type", ["api_key", "ssh_key", "password", "generic", None])
async def test_internal_create_refuses_any_type_but_the_managers(client, secret_type):
    body = {**_SHAPE, "name": "webhook-signing-key-t"}
    if secret_type is None:
        del body["type"]  # the default, `generic`
    else:
        body["type"] = secret_type
    resp = await client.post("/internal/secrets", json=body, headers=TOKEN)
    await _assert_refused_unstored(client, resp, MANAGED_TYPE_REFUSAL)


@pytest.mark.parametrize(
    "data",
    [
        {"hmac_key": "k", "extra-canary": "v"},
        {"other-canary": "k"},
        {"HMAC_KEY": "k"},
    ],
    ids=["extra-key", "other-key", "key-case"],
)
async def test_internal_create_refuses_data_without_exactly_the_managers_keys(client, data):
    resp = await client.post(
        "/internal/secrets",
        json={**_SHAPE, "name": "webhook-signing-key-d", "data": data},
        headers=TOKEN,
    )
    await _assert_refused_unstored(client, resp, MANAGED_DATA_REFUSAL, "canary", "HMAC_KEY")


@pytest.mark.parametrize(
    "name",
    ["webhook-signing-key-00000000-0000-4000-8000-000000000001", "webhook-signing-key-"],
    ids=["prefix-and-id", "prefix-alone"],
)
async def test_the_admin_create_refuses_a_name_reserved_for_managed_secrets(client, name):
    resp = await client.post(
        "/secrets",
        json={"name": name, "type": "token", "data": {"hmac_key": "k"}},
        headers=_token(),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": [
            {
                "type": "value_error",
                "loc": ["body", "name"],
                "msg": f"Value error, {RESERVED_NAME_REFUSAL}",
            }
        ]
    }
    assert (await client.get("/secrets", headers=_token())).json() == []


@pytest.mark.parametrize(
    "name",
    ["Webhook-signing-key-x", "lab-webhook-signing-key-x", "webhook-signing-key", "webhook_x"],
)
async def test_the_admin_create_accepts_a_name_that_only_resembles_the_prefix(client, name):
    resp = await client.post("/secrets", json={"name": name, "data": CREDENTIAL}, headers=_token())
    assert resp.status_code == 201, resp.text
    assert resp.json()["managed_by"] is None


# --- the token comes before the body -------------------------------------------

_NOT_JSON = b"{not json canary-1650"


class _Pulled:
    """A request body sent in pieces, counting the bytes the app pulled."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.pulled = 0

    async def __aiter__(self):
        for start in range(0, len(self.body), 1024):
            piece = self.body[start : start + 1024]
            self.pulled += len(piece)
            yield piece


@pytest.mark.parametrize(
    "headers", [h for h, _ in TOKEN_FAILURES], ids=[i for _, i in TOKEN_FAILURES]
)
@pytest.mark.parametrize(
    "body",
    [_NOT_JSON, b'["\\ud800"]', b" " * (settings.max_request_body_bytes + 1)],
    ids=["not-json", "lone-surrogate", "over-the-limit"],
)
async def test_internal_create_without_the_token_is_403_and_reads_nothing_of_the_body(
    client, headers, body
):
    """For any body: the token is checked before FastAPI reads the body, so neither
    the JSON decode, the lone-surrogate check, nor the body limit answers first."""
    stream = _Pulled(body)
    resp = await client.post(
        "/internal/secrets",
        content=stream,
        headers={"content-type": "application/json", **headers},
    )
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}
    assert stream.pulled == 0


async def test_internal_create_with_the_token_reads_the_body_and_answers_its_errors(client):
    """With the token, the body is read and judged as on every route: a body that
    is not JSON is the shared 422 with no echo, one over the limit is the 413."""
    not_json = await client.post(
        "/internal/secrets",
        content=_NOT_JSON,
        headers={"content-type": "application/json", **TOKEN},
    )
    assert not_json.status_code == 422
    assert [item["type"] for item in not_json.json()["detail"]] == ["json_invalid"]
    assert all(set(item) == {"type", "loc", "msg"} for item in not_json.json()["detail"])
    assert b"canary" not in not_json.content
    over = await client.post(
        "/internal/secrets",
        content=b" " * (settings.max_request_body_bytes + 1),
        headers={"content-type": "application/json", **TOKEN},
    )
    assert over.status_code == 413
    assert over.json() == {"detail": [body_too_large_error(settings.max_request_body_bytes)]}


@pytest.mark.parametrize(
    "path",
    ["/internal/secrets/not-a-uuid?managed_by=nobody", f"/internal/secrets/{uuid.uuid4()}"],
    ids=["bad-path-and-query", "no-query"],
)
async def test_internal_delete_without_the_token_is_403_whatever_the_path_and_query(client, path):
    resp = await client.delete(path, headers={"X-Internal-Token": "wrong"})
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


@pytest.mark.parametrize(
    "headers", [h for h, _ in TOKEN_FAILURES], ids=[i for _, i in TOKEN_FAILURES]
)
@pytest.mark.parametrize(
    "path",
    [
        "/internal/secrets/not-a-uuid/value",
        "/internal/secrets/00000000-0000-0000-0000-00000000000g/value",
        "/internal/secrets/by-name/%00/value",
        f"/internal/secrets/by-name/{'n' * 300}/value",
    ],
    ids=["by-id-not-a-uuid", "by-id-almost-a-uuid", "by-name-nul", "by-name-long"],
)
async def test_internal_reveal_without_the_token_is_403_whatever_the_path(client, headers, path):
    """The reveals check the token in the route class too, before the path is
    validated: an id that is not a UUID is 403, not 422. The by-name path takes any
    text, so no name fails validation; a NUL and a name past the column's length
    are pinned to the same 403."""
    resp = await client.get(path, headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/internal/secrets"),
        ("DELETE", f"/internal/secrets/{uuid.UUID(int=1)}?managed_by=integration"),
        ("GET", f"/internal/secrets/{uuid.UUID(int=1)}/value"),
        ("GET", "/internal/secrets/by-name/webhook-signing-key-x/value"),
    ],
    ids=["create", "delete", "reveal-by-id", "reveal-by-name"],
)
@pytest.mark.parametrize(
    "token", [b"\xe9", b"test-token\xe9", b"\xfftest-token"], ids=["alone", "suffix", "prefix"]
)
async def test_an_internal_token_holding_a_non_ascii_byte_is_403(client, method, path, token):
    """A header byte past ASCII reaches the app as a non-ASCII character; it is a
    wrong token like any other, never a 500."""
    resp = await client.request(method, path, headers={"X-Internal-Token": token})
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


# --- the internal delete ----------------------------------------------------------


def _delete_url(secret_id: str, managed_by: str | None = "integration") -> str:
    suffix = "" if managed_by is None else f"?managed_by={managed_by}"
    return f"/internal/secrets/{secret_id}{suffix}"


async def test_internal_delete_removes_a_secret_its_caller_manages(client, references):
    created = await _create_managed(client)
    resp = await client.delete(_delete_url(created["id"]), headers=TOKEN)
    assert resp.status_code == 204
    assert await _row(client, created["id"]) is None
    assert references["seen"] == [uuid.UUID(created["id"])]


@pytest.mark.parametrize(
    "headers", [h for h, _ in TOKEN_FAILURES], ids=[i for _, i in TOKEN_FAILURES]
)
@pytest.mark.parametrize("managed_by", ["integration", "not-a-service", None])
async def test_internal_delete_without_the_token_is_403_before_any_lookup(
    client, references, headers, managed_by
):
    created = await _create_managed(client)
    resp = await client.delete(_delete_url(created["id"], managed_by), headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}
    assert await _row(client, created["id"]) is not None
    assert references["seen"] == []


@pytest.mark.parametrize("row_manager", [None, "another-service"], ids=["unmanaged", "other"])
async def test_internal_delete_refuses_a_secret_its_caller_does_not_manage(
    client, references, row_manager
):
    created = await _create_managed(client)
    await _set_manager(client, created["id"], row_manager)
    before = await _row(client, created["id"])
    resp = await client.delete(_delete_url(created["id"]), headers=TOKEN)
    assert resp.status_code == 409
    assert resp.json() == {"detail": NOT_MANAGED_BY_CALLER_DETAIL}
    assert await _row(client, created["id"]) == before
    assert references["seen"] == []


@pytest.mark.parametrize("managed_by", [None, "not-a-service", "", "Integration"])
async def test_internal_delete_takes_only_a_listed_manager(client, managed_by):
    created = await _create_managed(client)
    resp = await client.delete(_delete_url(created["id"], managed_by), headers=TOKEN)
    assert resp.status_code == 422
    assert await _row(client, created["id"]) is not None


async def test_internal_delete_of_an_unknown_id_is_404(client):
    resp = await client.delete(_delete_url(str(uuid.uuid4())), headers=TOKEN)
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Secret not found"}


async def test_internal_delete_keeps_a_secret_a_hypervisor_references(client, references):
    """A hypervisor pointed at a webhook key before the key was marked managed
    keeps working: the internal delete runs the admin delete's reference check
    (OPS-SECRET-13) and refuses with the same 409."""
    created = await _create_managed(client)
    hv_id = str(uuid.uuid4())
    references["found"] = [{"id": hv_id, "name": "Proxmox A"}]
    resp = await client.delete(_delete_url(created["id"]), headers=TOKEN)
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "secret_in_use",
        "hypervisor_ids": [hv_id],
        "hypervisor_names": ["Proxmox A"],
    }
    assert await _row(client, created["id"]) is not None


async def test_internal_delete_fails_closed_when_the_reference_check_cannot_answer(
    client, references
):
    created = await _create_managed(client)
    references["error"] = HTTPException(
        status_code=503, detail="inventory service unreachable while checking secret references"
    )
    resp = await client.delete(_delete_url(created["id"]), headers=TOKEN)
    assert resp.status_code == 503
    assert await _row(client, created["id"]) is not None


async def test_no_log_record_of_a_managed_cycle_holds_the_value(client, monkeypatch, caplog):
    _grants(monkeypatch, view=False, manage=True)
    with caplog.at_level(logging.DEBUG):
        created = await _create_managed(client)
        await client.get(f"/internal/secrets/{created['id']}/value", headers=TOKEN)
        await client.get(f"/secrets/{created['id']}/value", headers=_token())
        await client.delete(_delete_url(created["id"]), headers=TOKEN)
    assert KEY_DATA["hmac_key"] not in caplog.text
