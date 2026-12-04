"""Secrets a service manages (issue #1650, OPS-SECRET-20 to OPS-SECRET-24).

The invariant: a secret whose `managed_by` is set is changed or removed only
through the internal-token routes. Every admin route that reveals, replaces, or
deletes a secret refuses it with the fixed 409 and changes nothing; the list and the
metadata read show it with its `managed_by`.

The space is enumerated, not sampled:

- `ROUTE_DECISIONS` classifies EVERY route the app serves, and
  `test_every_route_of_the_app_is_classified` fails on a route it does not name, so
  a future route that touches a secret is either refused for managed rows (and then
  walked by the refusal tests below) or allowed by a decision written here;
- every refused route is called by every caller that may call it (admin,
  superadmin, and for the reveal a holder of a `manage` grant), on a row managed by
  each known service and on one whose manager is unknown, and the row is read back
  byte for byte;
- the same routes on an unmanaged row still succeed, so the refusal is keyed on
  `managed_by` and nothing else.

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
from app.services.keyring import bootstrap_keyring
from app.services.managed import (
    MANAGED_SECRET_DETAILS,
    MANAGED_SECRET_FALLBACK_DETAIL,
    MANAGING_SERVICES,
    NOT_MANAGED_BY_CALLER_DETAIL,
    managed_secret_detail,
)
from fastapi import HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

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


def test_every_route_of_the_app_is_classified():
    """Read from the app's OpenAPI document, the surface the contract snapshot
    records (FastAPI keeps an included router's routes off `app.routes`). A route
    declared with `include_in_schema=False` is not in that document, so the three
    routers the app includes are checked to hold none; a hidden route on a fourth
    router would not be seen."""
    served = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }
    assert served == set(ROUTE_DECISIONS)
    included = [
        *routers.secrets.router.routes,
        *routers.secrets.keys_router.routes,
        *routers.internal.router.routes,
    ]
    assert len(included) == 11
    assert all(isinstance(r, APIRoute) and r.include_in_schema for r in included)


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
    name = "webhook-signing-key-taken"
    if existing == "unmanaged":
        created = await _create_unmanaged(client, name=name)
    else:
        created = await _create_managed(client, name=name)
    before = await _row(client, created["id"])
    resp = await client.post(
        "/internal/secrets",
        json={"name": name, "data": {"hmac_key": "other"}, "managed_by": "integration"},
        headers=TOKEN,
    )
    assert resp.status_code == 409
    assert resp.json() == {"detail": "A secret with this name already exists"}
    assert await _row(client, created["id"]) == before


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
