"""A text that must say something holds a character that is not white space (issues #2407
and #2494, INV-COL-8): `column_bounds.refuse_blank` is the one validator of every such field.

The space is inventory's request-text classification (`test_request_text_nul.py`): every
string leaf a route writes to a `String(n)` column is refused when blank, or is named here
with the reason it is not. Then the same refusal on create, update, import, and the internal
route, and what becomes of a row that was stored blank before the rule.
"""

import ast
import io
import itertools
import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.schemas import column_bounds
from app.schemas.device import InternalDevicePort
from app.schemas.driver_package import DriverUpdate
from app.schemas.template import SectionDefinition
from herd_common.column_text import column_length
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import add_driver, add_template, before_blank_names_were_refused
from tests.test_column_bounds import _BASE, _ROUTES, _STRING_FIELDS
from tests.test_request_text_nul import CLASSIFICATION

engine = create_async_engine("sqlite+aiosqlite:///:memory:")
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

BLANK = {
    "empty": "",
    "a space": " ",
    "spaces": "   ",
    "a tab": "\t",
    "a line break": "\r\n",
    "a no-break space": "\u00a0",
    "an em space": "\u2003",
    "an ideographic space": "\u3000",
}
# Kept as sent, a space at either end included (issue #2377 is about those), and a
# character that shows as nothing but is no white space.
KEPT = ["a", " a", "a ", "\ta\n", "0", "\u200b"]

# The leaves written to a `String(n)` column that may be blank, or are refused elsewhere.
NOT_REFUSED_HERE = {
    "BulkPortCreate.name_prefix": "the index after it makes each port's name not blank",
    "DriverUpdate.connection_type": "one of a fixed set of names",
    "POST /drivers body connection_type": "one of a fixed set of names",
    "POST /drivers body file": "a file name, held to its own rule (INV-DRV-3)",
    "PUT /drivers/{driver_id}/file body file": "a file name, held to its own rule (INV-DRV-3)",
}
_SCHEMAS = {schema.__name__: schema for schema in (*_BASE, DriverUpdate, InternalDevicePort)}
_BODIES = {**_BASE, DriverUpdate: {}, InternalDevicePort: {}}
_DRIVER_FORM = "POST /drivers body name"

_VARCHAR_LEAVES = [
    leaf
    for leaf, (_kind, _reason, *columns) in CLASSIFICATION.items()
    if columns and column_length(columns[0][0].__clause_element__()) is not None
]
FIELDS = [
    (_SCHEMAS[leaf.partition(".")[0]], leaf.partition(".")[2])
    for leaf in _VARCHAR_LEAVES
    if leaf not in NOT_REFUSED_HERE and leaf != _DRIVER_FORM
]
_FIELD_IDS = [f"{schema.__name__}.{field}" for schema, field in FIELDS]


# The item's `loc`, and an import reason's prefix, name the field.
REFUSAL = "Value error, must not be blank or whitespace"


# --- Every field, and the validator ---------------------------------------------------


def test_the_exemptions_name_leaves_there_are():
    assert set(NOT_REFUSED_HERE) <= set(_VARCHAR_LEAVES)
    # The names the issue lists are in the table, the bulk prefix apart, with a driver's and a
    # reported port's, which have no row in the other one.
    assert len(FIELDS) == len(_STRING_FIELDS) - 1 + 2
    assert {field for _, field in FIELDS} == {
        "name",
        "vendor",
        "model",
        "part_number",
        "endpoint",
        "hypervisor_type",
    }


@pytest.mark.parametrize("value", BLANK.values(), ids=list(BLANK))
@pytest.mark.parametrize(("schema", "field"), FIELDS, ids=_FIELD_IDS)
def test_a_blank_value_is_refused_by_name_on_create_and_update(schema, field, value):
    with pytest.raises(ValidationError) as exc:
        schema.model_validate({**_BODIES[schema], field: value})
    assert [(e["type"], e["loc"], e["msg"]) for e in exc.value.errors()] == [
        ("value_error", (field,), REFUSAL)
    ]


@pytest.mark.parametrize("value", KEPT, ids=ascii)
@pytest.mark.parametrize(("schema", "field"), FIELDS, ids=_FIELD_IDS)
def test_any_other_value_is_kept_as_sent(schema, field, value):
    assert getattr(schema.model_validate({**_BODIES[schema], field: value}), field) == value


def test_a_field_and_its_update_refuse_the_same_values():
    """The two part number rules had come apart (issue #2494)."""
    creates = {(s.__name__[: -len("Create")], f): s for s, f in FIELDS if "Create" in s.__name__}
    updates = {(s.__name__[: -len("Update")], f): s for s, f in FIELDS if "Update" in s.__name__}
    both = creates.keys() & updates.keys()
    assert {field for _, field in both} == {field for _, field in FIELDS}

    def refused(schema, field, value):
        try:
            schema.model_validate({**_BODIES[schema], field: value})
        except ValidationError:
            return True
        return False

    for key, value in itertools.product(both, [*BLANK.values(), *KEPT, "x" * 256]):
        _, field = key
        assert refused(creates[key], field, value) is refused(updates[key], field, value)


@pytest.mark.parametrize("schema", [s for s in _SCHEMAS.values() if "Template" in s.__name__])
def test_a_null_and_an_absent_part_number_are_accepted(schema):
    assert schema.model_validate({**_BASE[schema], "part_number": None}).part_number is None
    assert "part_number" not in schema.model_validate(_BASE[schema]).model_fields_set


@pytest.mark.parametrize("value", BLANK.values(), ids=list(BLANK))
def test_a_sections_name_is_judged_by_the_same_validator(value):
    with pytest.raises(ValidationError) as exc:
        SectionDefinition(name=value, fields=[])
    assert [e["msg"] for e in exc.value.errors()] == [REFUSAL]


def test_the_generated_schema_says_at_least_one_character():
    schemas = app.openapi()["components"]["schemas"]
    for schema, field in FIELDS:
        described = schemas[schema.__name__]["properties"][field]
        text = described.get("anyOf", [described])[0]
        assert (text["type"], text["minLength"]) == ("string", 1), (schema, field)
        assert text["maxLength"] >= 50


# --- No second copy --------------------------------------------------------------------


def _own_blank_checks(source: str) -> list[int]:
    """The lines that ask whether a text is empty once stripped: `not x.strip()`, a
    comparison of `x.strip()`, or an `if`, `while`, or `and`/`or` on it."""

    def stripped(node) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strip"
            and not node.args
        )

    found = set()
    for node in ast.walk(ast.parse(source)):
        asked = []
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            asked = [node.operand]
        elif isinstance(node, ast.If | ast.IfExp | ast.While):
            asked = [node.test]
        elif isinstance(node, ast.BoolOp):
            asked = node.values
        elif isinstance(node, ast.Compare):
            asked = [node.left, *node.comparators]
        found |= {node.lineno for item in asked if stripped(item)}
    return sorted(found)


def test_no_other_schema_module_judges_a_blank_text():
    folder = Path(column_bounds.__file__).parent
    found = {
        path.name: _own_blank_checks(path.read_text())
        for path in folder.glob("*.py")
        if path.name != "column_bounds.py"
    }
    assert "template.py" in found
    assert {name: lines for name, lines in found.items() if lines} == {}


@pytest.mark.parametrize(
    "line",
    [
        "if not v.strip(): pass",
        "ok = v.strip() == ''",
        "if v.strip(): pass",
        "ok = v and v.strip()",
    ],
)
def test_the_scan_finds_a_second_check(line):
    assert _own_blank_checks(line) == [1]


@pytest.mark.parametrize("line", ["v = v.strip()", "ok = is_blank(v)", "ok = not v.strip('/')"])
def test_the_scan_leaves_an_honest_line_alone(line):
    assert _own_blank_checks(line) == []


# --- Through the routes ------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def _setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    async def _db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": "00000000-0000-0000-0000-000000000001",
        "username": "admin",
        "role": "admin",
    }
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.driver_service.delete_object"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


@pytest.mark.parametrize(("schema", "field"), [f for f in FIELDS if f[0] in _ROUTES])
async def test_each_route_answers_the_one_422(client, schema, field):
    method, path = _ROUTES[schema]
    resp = await client.request(
        method, path, json={**_BASE[schema], field: " \t"}, headers={"x-internal-token": "t"}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": [{"type": "value_error", "loc": ["body", field], "msg": REFUSAL}]
    }


async def test_a_driver_upload_and_update_refuse_a_blank_name(client):
    files = {"file": ("d.zip", io.BytesIO(b"PK\x03\x04x"), "application/zip")}
    data = {"name": " ", "connection_type": "Management"}
    upload = await client.post("/drivers", data=data, files=files)
    driver_id = await add_driver(client, "Drv")
    update = await client.put(f"/drivers/{driver_id}", json={"name": " "})
    for resp in (upload, update):
        assert resp.status_code == 422, resp.text
        [item] = resp.json()["detail"]
        assert (item["type"], item["loc"]) == ("value_error", ["body", "name"])
        assert item["msg"] == REFUSAL
    # An empty form text is an absent one; an empty name in a body is a blank name.
    files = {"file": ("d.zip", io.BytesIO(b"PK\x03\x04x"), "application/zip")}
    unnamed = await client.post("/drivers", data={**data, "name": ""}, files=files)
    assert [i["msg"] for i in unnamed.json()["detail"]] == ["Field required"]
    emptied = await client.put(f"/drivers/{driver_id}", json={"name": ""})
    assert (emptied.status_code, emptied.json()["detail"][0]["msg"]) == (422, REFUSAL)
    assert [d["name"] for d in (await client.get("/drivers")).json()["items"]] == ["Drv"]


async def _stored_blank(client) -> dict[str, tuple[str, dict]]:
    """One row of each kind stored under a blank name before the rule: its path and an
    update of another field."""
    driver = await add_driver(client, " ")
    template = await add_template(client, "  ", driver)
    port_template = {"name": "P", "template_type": "port", "sections": template["sections"]}
    with before_blank_names_were_refused():
        port_template = (await client.post("/templates", json=port_template)).json()
        group = (await client.post("/device-groups", json={"name": " "})).json()
        device = {"name": " ", "template_id": template["id"], "topology_type": "PHYSICAL"}
        device = (await client.post("/devices", json=device)).json()
        port = {"name": " ", "template_id": port_template["id"]}
        port = (await client.post(f"/devices/{device['id']}/ports", json=port)).json()
    return {
        "driver": (f"/drivers/{driver}", {"description": "new"}),
        "template": (f"/templates/{template['id']}", {"description": "new"}),
        "group": (f"/device-groups/{group['id']}", {"description": "new"}),
        "device": (f"/devices/{device['id']}", {"status": "OFFLINE"}),
        "port": (f"/ports/{port['id']}", {"field_data": {"k": "new"}}),
    }


@pytest.mark.parametrize("kind", ["driver", "template", "group", "device", "port"])
async def test_a_row_stored_blank_is_read_and_updated_and_can_be_named(client, kind):
    path, change = (await _stored_blank(client))[kind]
    # The rows are read back as they are: no migration rewrites them.
    changed = await client.put(path, json=change)
    assert changed.status_code == 200, changed.text
    [(field, value)] = change.items()
    assert changed.json()[field] == value
    blank = changed.json()["name"]
    assert blank.strip() == "" and blank

    # A body that repeats the blank name is refused, and changes nothing.
    repeated = await client.put(path, json={**change, "name": blank})
    assert (repeated.status_code, repeated.json()["detail"][0]["msg"]) == (422, REFUSAL)

    # A port's rename asks cabling whether a cable names it; here none does.
    with patch("app.services.port_service.assert_port_uncabled", new=AsyncMock()):
        named = await client.put(path, json={"name": "Named"})
    assert (named.status_code, named.json()["name"]) == (200, "Named")


async def test_a_template_stored_with_a_blank_part_number_keeps_it_until_it_is_changed(client):
    driver = await add_driver(client, "Drv")
    with before_blank_names_were_refused():
        template = await add_template(client, "T", driver, part_number="   ")
    path = f"/templates/{template['id']}"
    assert (await client.get(path)).json()["part_number"] == "   "

    kept = await client.put(path, json={"description": "new"})
    assert (kept.status_code, kept.json()["part_number"]) == (200, "   ")
    refused = await client.put(path, json={"part_number": "   ", "description": "newer"})
    assert (refused.status_code, refused.json()["detail"][0]["msg"]) == (
        422,
        REFUSAL,
    )
    assert (await client.get(path)).json()["description"] == "new"
    cleared = await client.put(path, json={"part_number": None})
    assert (cleared.status_code, cleared.json()["part_number"]) == (200, None)


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_import_row_with_a_blank_part_number_is_rejected_new_or_stored(client, fmt):
    driver = await add_driver(client, "Drv")
    before = await add_template(client, "Stored", driver)
    exported = await client.get("/templates/export", params={"format": "json"})
    [record] = exported.json()["items"]
    rows = [{**record, "name": name, "part_number": "  "} for name in ("Stored", "New")]
    rows += [{**record, "name": "Plain", "part_number": ""}]
    if fmt == "json":
        content = json.dumps(rows)
    else:
        content = "name,driver_name,vendor,model,part_number,sections\n" + "".join(
            "{},Drv,V,M,{},{}\n".format(
                row["name"],
                row["part_number"],
                '"' + json.dumps(row["sections"]).replace('"', '""') + '"',
            )
            for row in rows
        )
    resp = await client.post(
        "/templates/import",
        params={"format": fmt},
        files={"file": (f"t.{fmt}", io.BytesIO(content.encode()), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    reason = f"part_number: {REFUSAL}"
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("Stored", "reject", reason),
        ("New", "reject", reason),
        ("Plain", "create", None),
    ]
    assert (await client.get(f"/templates/{before['id']}")).json() == before


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_what_an_export_of_rows_stored_blank_does_when_it_is_imported_back(client, fmt):
    driver = await add_driver(client, "Drv")
    with before_blank_names_were_refused():
        for name, part_number in (("Spaces", "  "), ("Empty", ""), (" ", "P1"), ("", "P2")):
            await add_template(client, name, driver, part_number=part_number)
    exported = await client.get("/templates/export", params={"format": fmt})
    resp = await client.post(
        "/templates/import",
        params={"format": fmt},
        files={"file": (f"t.{fmt}", io.BytesIO(exported.content), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    rows = {r["identity"]: (r["action"], r["reason"]) for r in resp.json()["rows"]}
    assert rows == {
        "Spaces": ("reject", f"part_number: {REFUSAL}"),
        "Empty": ("update", None),
        " ": ("update", None),
        None: ("reject", "missing required field: name"),
    }


async def test_the_internal_create_refuses_a_blank_name_and_generates_one_for_none(client):
    body = {"template_id": str(uuid.uuid4()), "reservation_id": str(uuid.uuid4())}
    headers = {"x-internal-token": "t"}
    blank = await client.post("/devices/internal", json={**body, "name": " "}, headers=headers)
    assert (blank.status_code, blank.json()["detail"][0]["msg"]) == (422, REFUSAL)
    # With no name the body is taken, and the request goes on to its next check.
    unnamed = await client.post("/devices/internal", json=body, headers=headers)
    assert unnamed.status_code != 422
