"""A template stores who created it (issue #2621, INV-TPL-30), through the real routes.

The caller is a real signed token, so the id a template stores is the one of the token
the request carries. The tables run every template type, both admin roles, and each way a
template is created or written afterwards.
"""

import ast
import inspect
import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import app as app_package
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.template import DeviceTemplate
from app.schemas.template import TemplateUpdate
from app.services import bulk_service
from app.services.template_service import create_template
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import add_driver, add_hypervisor

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ALICE, BOB, SOMEBODY = (str(uuid.UUID(int=n)) for n in (0xA, 0xB, 0xC))
TYPES = ("device", "port", "dynamic")
ADMIN_ROLES = ("admin", "superadmin")
SECTIONS = [{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}]
VALUES = {"vendor": "v", "model": "m", "sections": SECTIONS}
OTHER_SECTIONS = [{"name": "T", "fields": [{"key": "k", "label": "K2", "type": "string"}]}]


def _as(sub: str, role: str = "admin") -> dict:
    """The headers of a request by that account."""
    claims = {
        "sub": sub,
        "username": sub[-1],
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    token = jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
    return {"Authorization": f"Bearer {token}"}


async def _get_db():
    async with SessionLocal() as session:
        yield session


class _Lab:
    def __init__(self, client: AsyncClient, ids: dict):
        self.client = client
        self.ids = ids

    def body(self, name: str, kind: str, **more) -> dict:
        """A create body of that type."""
        refs = {
            "device": {"driver_id": self.ids["Drv"]},
            "port": {},
            "dynamic": {"driver_id": self.ids["Recipe"], "hypervisor_id": self.ids["hv"]},
        }[kind]
        return {"name": name, "template_type": kind, **VALUES, **refs, **more}

    @staticmethod
    def row(name: str, kind: str, **more) -> dict:
        """An import row of that type."""
        refs = {
            "device": {"driver_name": "Drv"},
            "port": {},
            "dynamic": {"driver_name": "Recipe", "hypervisor_name": "hv"},
        }[kind]
        return {"name": name, "template_type": kind, **VALUES, **refs, **more}

    async def create(self, sub: str, name: str, kind: str = "port", **more) -> dict:
        body = self.body(name, kind, **more)
        resp = await self.client.post("/templates", json=body, headers=_as(sub))
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def load(self, headers: dict, rows: list[dict], **params) -> dict:
        """The report of an import of the rows."""
        resp = await self.client.post(
            "/templates/import",
            params={"format": "json", **params},
            files={"file": ("t.json", io.BytesIO(json.dumps(rows).encode()), "text/plain")},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()


@pytest.fixture
async def lab():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.dependency_overrides[get_db] = _get_db
    with patch("app.services.driver_service.upload_object"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            client.headers = _as(SOMEBODY)
            ids = {
                "Drv": await add_driver(client, "Drv"),
                "Drv 2": await add_driver(client, "Drv 2"),
                "Recipe": await add_driver(client, "Recipe", "Hypervisor"),
                "Recipe 2": await add_driver(client, "Recipe 2", "Hypervisor"),
                "hv": await add_hypervisor(SessionLocal, "hv"),
                "hv 2": await add_hypervisor(SessionLocal, "hv 2"),
            }
            del client.headers["Authorization"]
            yield _Lab(client, ids)
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _stored() -> dict[str, tuple[str | None, str | None]]:
    """The creator and the last editor of every stored template, by its name."""
    async with SessionLocal() as db:
        rows = await db.execute(
            select(DeviceTemplate.name, DeviceTemplate.created_by, DeviceTemplate.modified_by)
        )
        return {name: tuple(None if i is None else str(i) for i in ids) for name, *ids in rows}


@pytest.mark.parametrize("role", ADMIN_ROLES)
@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("path", ["route", "import", "create-only import"])
async def test_a_created_template_names_the_account_of_the_request(lab, path, kind, role):
    if path == "route":
        resp = await lab.client.post(
            "/templates", json=lab.body("T", kind), headers=_as(ALICE, role)
        )
        assert resp.status_code == 201, resp.text
        assert (resp.json()["created_by"], resp.json()["modified_by"]) == (ALICE, None)
    else:
        params = {"create_only": "true"} if path == "create-only import" else {}
        report = await lab.load(_as(ALICE, role), [lab.row("T", kind)], **params)
        assert (report["created"], report["rejected"]) == (1, 0), report
    assert await _stored() == {"T": (ALICE, None)}


async def test_every_template_answer_has_the_creator_beside_the_last_editor(lab):
    """The list and the read for each role, and the internal read: whoever reads
    `modified_by` reads `created_by`."""
    made = await lab.create(ALICE, "T")
    path = f"/templates/{made['id']}"
    resp = await lab.client.put(path, json={"description": "d"}, headers=_as(BOB))
    answers = [resp.json()]
    for role in ("user", *ADMIN_ROLES):
        answers.append((await lab.client.get(path, headers=_as(SOMEBODY, role))).json())
        listed = await lab.client.get("/templates", headers=_as(SOMEBODY, role))
        answers += listed.json()["items"]
    internal = {"X-Internal-Token": settings.internal_api_token}
    answers.append((await lab.client.get(f"{path}/internal", headers=internal)).json())
    assert len(answers) == 8
    assert {(a["created_by"], a["modified_by"]) for a in answers} == {(ALICE, BOB)}


# One changed value for each field an update takes, by the template's type.
def _changes(ids: dict, kind: str) -> dict:
    common = {
        "name": "renamed",
        "exclusive": False,
        "icon": "i",
        "description": "d",
        "vendor": "v2",
        "model": "m2",
        "part_number": "p2",
        "sections": OTHER_SECTIONS,
        "poll_interval_seconds": 120,
    }
    driver = {"driver_id": ids["Recipe 2" if kind == "dynamic" else "Drv 2"]}
    if kind == "port":
        return common
    if kind == "device":
        return {**common, **driver}
    return {**common, **driver, "hypervisor_id": ids["hv 2"]}


@pytest.mark.parametrize("kind", TYPES)
async def test_no_update_changes_the_creator(lab, kind):
    """Each field an update takes, alone and then all at once, by another admin."""
    changes = _changes(lab.ids, kind)
    if kind == "dynamic":
        changes["port_template_id"] = (await lab.create(ALICE, "eth"))["id"]
        assert set(changes) == set(TemplateUpdate.model_fields)
    bodies = [*({field: value} for field, value in changes.items()), changes]
    for n, body in enumerate(bodies):
        made = await lab.create(ALICE, f"T{n}", kind)
        if len(body) > 1:
            body = {**body, "name": f"renamed {n}"}
        path = f"/templates/{made['id']}"
        resp = await lab.client.put(path, json=body, headers=_as(BOB))
        assert resp.status_code == 200, (body, resp.text)
        answer = resp.json()
        assert {field: answer[field] for field in body if field != "sections"} == {
            field: value for field, value in body.items() if field != "sections"
        }
        assert (answer["created_by"], answer["modified_by"]) == (ALICE, BOB), body
    stored = await _stored()
    stored.pop("eth", None)
    assert set(stored.values()) == {(ALICE, BOB)}


@pytest.mark.parametrize("kind", TYPES)
async def test_an_import_that_updates_leaves_the_creator(lab, kind):
    await lab.create(ALICE, "T", kind)
    row = lab.row("T", kind, description="from the file")
    report = await lab.load(_as(BOB), [row, lab.row("New", kind)])
    assert (report["created"], report["updated"]) == (1, 1), report
    assert await _stored() == {"T": (ALICE, BOB), "New": (BOB, None)}


@pytest.mark.parametrize("kind", TYPES)
async def test_no_later_write_moves_the_time_of_the_create(lab, kind):
    """Who created a template is judged with when (INV-BULK-31), so `created_at` stays too:
    through each field an update takes, all of them, an import that updates, and a create
    that is refused, each by another admin."""
    made = await lab.create(ALICE, "T", kind)
    at = datetime(2020, 1, 2, 3, 4, 5)
    async with SessionLocal() as db:
        await db.execute(update(DeviceTemplate).values(created_at=at))
        await db.commit()
    path, changes = f"/templates/{made['id']}", _changes(lab.ids, kind)
    for body in [*({field: value} for field, value in changes.items()), changes]:
        resp = await lab.client.put(path, json=body, headers=_as(BOB))
        assert resp.status_code == 200, (body, resp.text)
        assert datetime.fromisoformat(resp.json()["created_at"]).replace(tzinfo=None) == at, body
    report = await lab.load(_as(BOB), [lab.row("renamed", kind, description="from the file")])
    assert report["updated"] == 1, report
    report = await lab.load(_as(BOB), [lab.row("renamed", kind)], create_only="true")
    assert report["rejected"] == 1, report
    async with SessionLocal() as db:
        [stored] = (await db.execute(select(DeviceTemplate.created_at))).scalars()
    assert stored.replace(tzinfo=None) == at


@pytest.mark.parametrize("kind", TYPES)
async def test_a_refused_create_leaves_the_creator(lab, kind):
    await lab.create(ALICE, "T", kind)
    resp = await lab.client.post("/templates", json=lab.body("T", kind), headers=_as(BOB))
    assert resp.status_code == 409, resp.text
    report = await lab.load(_as(BOB), [lab.row("T", kind)], create_only="true")
    assert report["rejected"] == 1, report
    assert await _stored() == {"T": (ALICE, None)}


async def test_a_template_stored_before_names_nobody_and_stays_so(lab):
    made = await lab.create(ALICE, "T")
    async with SessionLocal() as db:
        await db.execute(update(DeviceTemplate).values(created_by=None))
        await db.commit()
    path = f"/templates/{made['id']}"
    assert (await lab.client.get(path, headers=_as(ALICE))).json()["created_by"] is None
    resp = await lab.client.put(path, json={"description": "d"}, headers=_as(BOB))
    assert (resp.json()["created_by"], resp.json()["modified_by"]) == (None, BOB)
    report = await lab.load(_as(ALICE), [lab.row("T", "port", vendor="v2")])
    assert report["updated"] == 1, report
    assert await _stored() == {"T": (None, ALICE)}


@pytest.mark.parametrize("field", ["created_by", "modified_by"])
async def test_an_account_named_by_the_request_itself_is_ignored(lab, field):
    """In a body, a query parameter, a header, and an import row: the token alone names
    the caller."""
    forged = {field: SOMEBODY}
    headers = {**_as(ALICE), field: SOMEBODY, "X-User-Id": SOMEBODY}
    resp = await lab.client.post(
        "/templates", json=lab.body("route", "port", **forged), params=forged, headers=headers
    )
    assert resp.status_code == 201, resp.text
    report = await lab.load(headers, [lab.row("import", "port", **forged)], **forged)
    assert report["created"] == 1, report
    assert await _stored() == {"route": (ALICE, None), "import": (ALICE, None)}

    path = f"/templates/{resp.json()['id']}"
    resp = await lab.client.put(
        path, json={"description": "d", **forged}, params=forged, headers=_as(BOB)
    )
    assert resp.status_code == 200, resp.text
    report = await lab.load(_as(BOB), [lab.row("import", "port", vendor="v2", **forged)], **forged)
    assert report["updated"] == 1, report
    assert await _stored() == {"route": (ALICE, BOB), "import": (ALICE, BOB)}


async def test_a_token_that_names_no_account_creates_nothing(lab):
    resp = await lab.client.post(
        "/templates", json=lab.body("T", "port"), headers=_as("not-an-account-id")
    )
    assert (resp.status_code, resp.json()) == (401, {"detail": "Invalid subject in token"})
    assert await _stored() == {}


async def test_the_internal_token_creates_no_template(lab):
    """No create of a template is a service's own: without a bearer token there is none."""
    internal = {"X-Internal-Token": settings.internal_api_token}
    resp = await lab.client.post("/templates", json=lab.body("T", "port"), headers=internal)
    assert resp.status_code in (401, 403), resp.text
    file = {"file": ("t.json", io.BytesIO(b"[]"), "text/plain")}
    resp = await lab.client.post("/templates/import", files=file, headers=internal)
    assert resp.status_code in (401, 403), resp.text
    assert await _stored() == {}


@pytest.mark.parametrize("path", ["dry run", "rehearsal"])
async def test_a_rehearsed_create_is_the_callers_and_stores_nothing(lab, monkeypatch, path):
    asked = []

    async def create(db, data, **kwargs):
        stored = await create_template(db, data, **kwargs)
        asked.append((stored.name, str(stored.created_by)))
        return stored

    monkeypatch.setattr(bulk_service, "create_template", create)
    rows = [lab.row(kind, kind) for kind in TYPES]
    if path == "dry run":
        report = await lab.load(_as(ALICE), rows, dry_run="true")
    else:
        body = json.dumps({"templates": rows, "devices": []}).encode()
        file = {"file": ("r.json", io.BytesIO(body), "application/json")}
        resp = await lab.client.post("/import/rehearsal", files=file, headers=_as(ALICE))
        assert resp.status_code == 200, resp.text
        report = resp.json()["templates"]
    assert report["created"] == len(TYPES), report
    assert asked == [(kind, ALICE) for kind in TYPES]
    assert await _stored() == {}


async def test_the_export_names_no_creator(lab):
    """Who created a template is a fact of this installation, not of the file."""
    await lab.create(ALICE, "T")
    assert "created_by" not in bulk_service.TEMPLATE_CSV_COLUMNS
    for fmt in ("json", "csv"):
        resp = await lab.client.get("/templates/export", params={"format": fmt}, headers=_as(ALICE))
        assert resp.status_code == 200, resp.text
        assert "created_by" not in resp.text and ALICE not in resp.text


def test_a_create_that_names_no_creator_cannot_be_called():
    parameter = inspect.signature(create_template).parameters["created_by"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty
    with pytest.raises(TypeError, match="created_by"):
        create_template(None, None)


def _template_inserts(source: str) -> list[str]:
    """The function (or `<module>`) around each call in the source that calls the model by
    its name, bare or as an attribute, or whose own name holds `insert` and that names the
    model anywhere in it, a call that only passes it to such a name included. A row made in
    another way is not seen: through another name for the model or its table, a call that
    is handed the model (`partial`), a copy of a stored row, or SQL text."""
    found = []

    def names_model(node: ast.AST) -> bool:
        name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
        return name == "DeviceTemplate"

    def visit(node: ast.AST, owner: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = node.name
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            inserts = "insert" in (called or "") and any(
                names_model(inner) for inner in ast.walk(node)
            )
            if names_model(node.func) or inserts:
                found.append(owner)
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    visit(ast.parse(source), "<module>")
    return found


def test_one_function_of_the_service_makes_a_template_row_for_a_caller():
    """`create_template` is where a caller has to name the creator, so no other place of
    the service may make a row of its own but the startup that stores "Network card",
    which no account creates (INV-TPL-37)."""
    root = Path(app_package.__path__[0])
    found = [
        (path.relative_to(root).as_posix(), owner)
        for path in sorted(root.rglob("*.py"))
        for owner in _template_inserts(path.read_text())
    ]
    assert found == [
        ("services/network_card.py", "ensure_network_card_template"),
        ("services/template_service.py", "create_template"),
    ]


@pytest.mark.parametrize(
    "source, owners",
    [
        ("def f(): DeviceTemplate(name='x')", ["f"]),
        ("async def f(): return models.DeviceTemplate()", ["f"]),
        ("DeviceTemplate(name='x')", ["<module>"]),
        ("def f(): db.execute(insert(DeviceTemplate).values(name='x'))", ["f"]),
        ("def f(): db.execute(DeviceTemplate.__table__.insert())", ["f"]),
        ("def f(): db.bulk_insert_mappings(DeviceTemplate, rows)", ["f"]),
        (
            "def f(): select(DeviceTemplate); update(DeviceTemplate); is_a(t, DeviceTemplate)",
            [],
        ),
        ("def f(t: DeviceTemplate) -> DeviceTemplate: return t", []),
    ],
)
def test_the_scan_for_new_template_rows_sees_what_it_says(source, owners):
    assert _template_inserts(source) == owners
