"""Who reads a connection's `notes` (TOPO-CONN-9).

The invariant: an admin or superadmin reads a connection's `notes`; an answer to any
other signed-in caller carries the key with null, whether or not the connection has
notes, and every other field as an admin reads it. No read changes the stored row.

The space is every route of the service whose answer declares `notes`, taken from the
OpenAPI schema: ``NOTES_ROUTES`` says for each who may call it, and
``test_every_answer_that_declares_notes_is_in_the_table`` fails on one that is not
listed. An answer with no declared schema cannot be judged that way, so those routes are
listed too. The scan reads declared field names in the OpenAPI schema. It does not see
notes under another name or inside a free-form object, a route left out of the schema, or
an error's text.

Callers hold real tokens; inventory is one ``httpx.MockTransport`` behind the real
``call_service``.
"""

from __future__ import annotations

import json
import uuid

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.services.connection_service import answered_connection
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

INTERNAL_TOKEN = "test-internal-token"
NOTES = "Rack 4, panel 2, ports 7 and 8"
ADMIN_ROLES = ("admin", "superadmin")
# A role this service does not know, and a token with none, read what a user reads.
OTHER_ROLES = ("user", "a-role-added-later", None)

READ = "any signed-in caller"
ADMIN = "admin only"
INTERNAL = "internal token only"
NOTES_ROUTES = {
    ("GET", "/connections"): READ,
    ("GET", "/connections/{connection_id}"): READ,
    ("POST", "/connections"): ADMIN,
    ("PATCH", "/connections/{connection_id}"): ADMIN,
    ("GET", "/connections/internal"): INTERNAL,
}
# The answers with no declared schema: none is built from a connection.
UNDECLARED_ANSWERS = {
    ("GET", "/health"),
    ("GET", "/topologies/export"),
    ("POST", "/internal/forks/{reservation_id}/archive"),
}

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", False)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def visible():
    """The device ids inventory answers as visible to a non-admin caller."""
    ids: set[uuid.UUID] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device-groups/visible-devices":
            return httpx.Response(200, json={"device_ids": [str(d) for d in ids]})
        assert request.url.path == "/internal/devices/batch"
        return httpx.Response(
            200,
            json=[
                {"id": d, "name": f"device {d}", "connection_type": "Management", "status": "x"}
                for d in json.loads(request.content)["device_ids"]
            ],
        )

    async with internal_client_lifespan(transport=httpx.MockTransport(handler)):
        yield ids


@pytest.fixture
async def client(visible):
    async def db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _as(role: str | None) -> dict[str, str]:
    claims = {"sub": str(uuid.uuid4()), "username": "someone"}
    if role is not None:
        claims["role"] = role
    token = jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
    return {"Authorization": f"Bearer {token}"}


async def _cable(notes: str | None = NOTES) -> Connection:
    async with TestSessionLocal() as db:
        row = Connection(
            device_a_id=uuid.uuid4(),
            port_a="eth0",
            device_b_id=uuid.uuid4(),
            port_b="eth1",
            notes=notes,
            created_by="the-admin",
            modified_by="the-other-admin",
        )
        db.add(row)
        await db.commit()
        return row


async def _stored_notes(connection_id: uuid.UUID) -> str | None:
    async with TestSessionLocal() as db:
        return (await db.get(Connection, connection_id)).notes


async def _reads(client: AsyncClient, cable: Connection, role: str | None) -> list[dict]:
    """The connection as each read route answers it to a caller of this role."""
    answers = []
    for method, path in (route for route, who in NOTES_ROUTES.items() if who == READ):
        url = path.format(connection_id=cable.id)
        resp = await client.request(method, url, headers=_as(role))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        answers.append(body["items"][0] if "items" in body else body)
    for end in (cable.device_a_id, cable.device_b_id):
        url = f"/connections?device_id={end}"
        resp = await client.get(url, headers=_as(role))
        assert resp.status_code == 200, resp.text
        answers += resp.json()["items"]
    return answers


def _schema_names(node, components: dict, found: set[str]) -> set[str]:
    """Every component schema a schema reaches, through any nesting."""
    if isinstance(node, dict):
        name = str(node.get("$ref", "")).rpartition("/")[2]
        if name and name not in found:
            found.add(name)
            _schema_names(components[name], components, found)
        for value in node.values():
            _schema_names(value, components, found)
    elif isinstance(node, list):
        for value in node:
            _schema_names(value, components, found)
    return found


def test_every_answer_that_declares_notes_is_in_the_table():
    spec = app.openapi()
    components = spec["components"]["schemas"]
    declares, undeclared = set(), set()
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            for status, answer in operation["responses"].items():
                if not status.startswith("2") or status == "204":
                    continue
                schema = answer.get("content", {}).get("application/json", {}).get("schema")
                names = _schema_names(schema, components, set())
                if not names:
                    undeclared.add((method.upper(), path))
                if any("notes" in components[n].get("properties", {}) for n in names):
                    declares.add((method.upper(), path))
    assert declares == set(NOTES_ROUTES)
    assert undeclared == UNDECLARED_ANSWERS


@pytest.mark.parametrize("route", [r for r, who in NOTES_ROUTES.items() if who == ADMIN])
async def test_a_route_the_table_calls_admin_only_refuses_a_user(client, route):
    method, path = route
    resp = await client.request(
        method, path.format(connection_id=uuid.uuid4()), headers=_as("user")
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.parametrize("notes", [NOTES, "", None])
@pytest.mark.parametrize("side", ["a", "b", "both"])
@pytest.mark.parametrize("role", OTHER_ROLES)
async def test_a_caller_who_is_not_an_admin_reads_null_notes(client, visible, role, side, notes):
    cable = await _cable(notes)
    visible.update(
        device
        for end, device in (("a", cable.device_a_id), ("b", cable.device_b_id))
        if side in (end, "both")
    )
    for mine, admins in zip(
        await _reads(client, cable, role), await _reads(client, cable, "admin"), strict=True
    ):
        assert mine["notes"] is None
        assert admins["notes"] == notes
        # The two reads differ in `notes` and in which end the caller may read.
        ends = {"device_a_visible", "device_b_visible"}
        assert mine.keys() == admins.keys()
        assert {k for k in mine if mine[k] != admins[k]} <= {"notes"} | ends
        assert (mine["created_by"], mine["modified_by"]) == ("the-admin", "the-other-admin")


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_an_admin_reads_the_notes(client, role):
    cable = await _cable()
    assert [answer["notes"] for answer in await _reads(client, cable, role)] == [NOTES] * 4


async def test_a_caller_with_no_visible_end_reads_no_row(client, visible):
    cable = await _cable()
    for sees in (set(), {uuid.uuid4()}):
        visible.clear()
        visible.update(sees)
        listed = await client.get("/connections", headers=_as("user"))
        assert (listed.status_code, listed.json()["items"]) == (200, [])
        single = await client.get(f"/connections/{cable.id}", headers=_as("user"))
        assert (single.status_code, single.json()) == (404, {"detail": "Connection not found"})


async def test_a_page_answers_null_notes_on_every_row(client, visible):
    cables = [await _cable(f"note {i}") for i in range(3)]
    visible.update(c.device_a_id for c in cables)
    page = (await client.get("/connections", headers=_as("user"))).json()
    assert [item["notes"] for item in page["items"]] == [None, None, None]
    admins = (await client.get("/connections", headers=_as("admin"))).json()
    assert {item["notes"] for item in admins["items"]} == {"note 0", "note 1", "note 2"}


async def test_the_answer_is_a_copy_and_the_row_keeps_its_notes(client, visible):
    """A row in a live session is not marked changed by being answered, so a commit after
    the answer writes nothing; and an admin reads the notes after a non-admin's reads."""
    cable = await _cable()
    async with TestSessionLocal() as db:
        row = await db.get(Connection, cable.id)
        assert answered_connection(row, {cable.device_a_id}).notes is None
        assert answered_connection(row, set()).notes is None
        assert answered_connection(row, None).notes == NOTES
        assert row.notes == NOTES
        assert not inspect(row).modified
        await db.commit()
    assert await _stored_notes(cable.id) == NOTES

    visible.add(cable.device_a_id)
    for answer in await _reads(client, cable, "user"):
        assert answer["notes"] is None
    for answer in await _reads(client, cable, "admin"):
        assert answer["notes"] == NOTES


async def test_no_write_of_a_non_admin_reaches_the_stored_notes(client, visible):
    """A row sent back as it was read, `notes` null, is refused by every write route, and
    an admin then reads the notes as they were."""
    cable = await _cable()
    visible.update({cable.device_a_id, cable.device_b_id})
    as_read = (await _reads(client, cable, "user"))[1]
    body = {k: as_read[k] for k in ("device_a_id", "port_a", "device_b_id", "port_b", "notes")}
    url = f"/connections/{cable.id}"
    sharing = {"sharing": "exclusive", "connection_ids": [str(cable.id)]}
    for method, path, sent in (
        ("POST", "/connections", body),
        ("POST", "/connections/bulk", {"items": [body]}),
        ("PATCH", url, as_read),
        ("PATCH", url, sharing),
        ("DELETE", url, None),
    ):
        resp = await client.request(method, path, json=sent, headers=_as("user"))
        assert resp.status_code == 403, f"{method} {path}: {resp.text}"
    # No route replaces a stored connection's notes, for an admin either: the only edit
    # takes the sharing alone, and leaves the notes.
    with_notes = await client.patch(url, json={**sharing, "notes": None}, headers=_as("admin"))
    assert with_notes.status_code == 422
    changed = await client.patch(url, json=sharing, headers=_as("admin"))
    assert (changed.status_code, changed.json()["notes"]) == (200, NOTES)
    assert await _stored_notes(cable.id) == NOTES
    assert (await _reads(client, cable, "admin"))[1]["notes"] == NOTES
    assert (await client.get("/connections", headers=_as("admin"))).json()["total"] == 1


async def test_a_create_answers_the_admin_the_notes_it_stored(client):
    body = {
        "device_a_id": str(uuid.uuid4()),
        "port_a": "p1",
        "device_b_id": str(uuid.uuid4()),
        "port_b": "p2",
        "notes": NOTES,
    }
    resp = await client.post("/connections", json=body, headers=_as("admin"))
    assert (resp.status_code, resp.json()["notes"]) == (201, NOTES)


async def test_the_internal_list_needs_the_token_whoever_the_caller_is(client):
    """A signed-in caller's own token does not open it; the internal token reads the rows
    whole."""
    await _cable()
    for role in ("user", "admin"):
        without = await client.get("/connections/internal", headers=_as(role))
        assert without.status_code == 422
        wrong = {**_as(role), "X-Internal-Token": "not-the-token"}
        assert (await client.get("/connections/internal", headers=wrong)).status_code == 403
    resp = await client.get("/connections/internal", headers={"X-Internal-Token": INTERNAL_TOKEN})
    assert [item["notes"] for item in resp.json()["items"]] == [NOTES]
