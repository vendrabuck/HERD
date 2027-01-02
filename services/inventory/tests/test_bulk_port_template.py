"""The port template a dynamic template names travels in the template files by its name
(issue #2653; INV-BULK-2, INV-BULK-35), through the real export and import routes."""

import csv
import io
import json

import pytest
from app.database import Base
from app.models.template import DeviceTemplate
from app.services.bulk_service import TEMPLATE_CSV_COLUMNS, _import_order
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._machine_lab import SECTIONS, open_lab

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def lab():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with open_lab(SessionLocal) as made:
        yield made
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _named() -> dict[str, str | None]:
    """The port template's name by the dynamic template's."""
    async with SessionLocal() as db:
        rows = (await db.execute(select(DeviceTemplate))).scalars().all()
        names = {row.id: row.name for row in rows}
        return {
            row.name: names.get(row.port_template_id)
            for row in rows
            if row.template_type == "dynamic"
        }


async def _load(lab, text: str, fmt: str = "json", route: str = "/templates/import", **params):
    files = {"file": ("t", io.BytesIO(text.encode()), "text/plain")}
    return (
        await lab.send("POST", route, 200, params={"format": fmt, **params}, files=files)
    ).json()


async def _refs(lab) -> dict:
    """The driver and the hypervisor a dynamic row names."""
    await lab.driver("Hypervisor", "recipe")
    await lab.hypervisor("hv")
    return {"driver_name": "recipe", "hypervisor_name": "hv"}


def _row(name: str, kind: str = "port", **more) -> dict:
    return {"name": name, "template_type": kind, "sections": SECTIONS, **more}


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("port_name", ["eth", "zz last", " outer ", "=sum"])
async def test_an_export_imported_elsewhere_names_the_same_port_template(lab, fmt, port_name):
    """Into an installation that has neither template, whichever the file lists first, and
    back into the one it came from, where it changes nothing."""
    refs = {
        "driver_id": await lab.driver("Hypervisor", "recipe"),
        "hypervisor_id": await lab.hypervisor("hv"),
    }
    eth = await lab.template(port_name, "port")
    named = await lab.template("m named", "dynamic", port_template_id=eth["id"], **refs)
    plain = await lab.template("m plain", "dynamic", **refs)
    text = (await lab.send("GET", "/templates/export", 200, params={"format": fmt})).text
    if fmt == "json":
        cells = {item["name"]: item["port_template_name"] for item in json.loads(text)["items"]}
    else:
        rows = list(csv.DictReader(io.StringIO(text)))
        assert list(rows[0]) == TEMPLATE_CSV_COLUMNS
        cells = {row["name"]: row["port_template_name"] for row in rows}
        assert cells["m plain"] == ""
    assert cells["m named"].lstrip("'") == port_name
    wanted = {"m named": port_name, "m plain": None}

    report = await _load(lab, text, fmt)
    assert (report["created"], report["updated"], report["rejected"]) == (0, 4, 0), report
    assert await _named() == wanted
    for template in (named, plain, eth):
        await lab.send("DELETE", f"/templates/{template['id']}", 204)
    for dry_run in ("true", "false"):
        report = await _load(lab, text, fmt, dry_run=dry_run)
        assert (report["created"], report["updated"], report["rejected"]) == (3, 1, 0), report
        assert [row["row"] for row in report["rows"]] == [0, 1, 2, 3]
    assert await _named() == wanted


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("names", ["nothing", "a device template", "a dynamic template"])
async def test_a_row_that_names_no_port_template_is_refused_by_the_name(lab, stored, names):
    refs = await _refs(lab)
    wanted = {"nothing": "gone", "a device template": "t of d", "a dynamic template": "vm"}[names]
    await lab.device("d")
    await lab.dynamic("vm")
    if stored:
        await _load(lab, json.dumps([_row("x", "dynamic", **refs)]))
    before = await _named()
    row = _row("x", "dynamic", port_template_name=wanted, description="new", **refs)
    report = await _load(lab, json.dumps([row]))
    assert report["rows"][0]["reason"] == f"port template not found by name: {wanted!r}"
    assert (report["rejected"], await _named()) == (1, before)


async def test_a_row_of_another_type_names_no_port_template(lab):
    driver = await lab.driver("Management", "drv")
    await lab.template("eth", "port")
    await lab.template("dev", "device", driver_id=driver)
    rows = [
        _row("dev", "device", driver_name="drv", port_template_name="eth"),
        _row("new", "device", driver_name="drv", port_template_name="eth", vendor="v", model="m"),
        _row("port", port_template_name="eth"),
    ]
    report = await _load(lab, json.dumps(rows))
    assert [row["action"] for row in report["rows"]] == ["reject"] * 3
    for row in report["rows"]:
        assert "port_template_id is only valid on dynamic templates" in row["reason"]


async def test_a_cell_left_out_or_empty_keeps_what_is_stored(lab):
    refs = await _refs(lab)
    first = [_row("eth"), _row("vm", "dynamic", port_template_name="eth", **refs)]
    await _load(lab, json.dumps(first))
    for cell in ({}, {"port_template_name": None}, {"port_template_name": ""}):
        report = await _load(lab, json.dumps([_row("vm", "dynamic", **refs, **cell)]))
        assert report["updated"] == 1, report
        assert await _named() == {"vm": "eth"}
    report = await _load(lab, json.dumps([_row("vm", "dynamic", port_template_name=7, **refs)]))
    assert report["rows"][0]["reason"] == "port_template_name: must be a string"


async def test_a_port_template_that_is_refused_is_not_found(lab):
    refs = await _refs(lab)
    rows = [
        _row("vm", "dynamic", port_template_name="eth", **refs),
        {**_row("eth"), "sections": []},
    ]
    report = await _load(lab, json.dumps(rows))
    assert [(r["row"], r["action"]) for r in report["rows"]] == [(0, "reject"), (1, "reject")]
    assert report["rows"][0]["reason"] == "port template not found by name: 'eth'"


async def test_a_rehearsal_of_templates_finds_a_port_template_of_the_file(lab):
    refs = await _refs(lab)
    rows = [_row("vm", "dynamic", port_template_name="eth", **refs), _row("eth")]
    document = json.dumps({"templates": rows, "devices": []})
    report = await _load(lab, document, route="/import/rehearsal")
    assert report["templates"]["created"] == 2, report
    assert await _named() == {}


def test_only_a_port_template_another_row_names_is_moved():
    def order(*rows):
        return _import_order([{"name": n, "port_template_name": p} for n, p in rows])

    assert order(("b", None), ("a", ""), ("c", None)) == [0, 1, 2]
    assert order(("vm", "eth"), ("a", None), ("eth", None)) == [2, 0, 1]
    # Two rows of one name keep their order, and an outer space finds the stripped name too.
    assert order(("vm", "eth"), ("eth", None), ("eth", "x")) == [1, 2, 0]
    assert order(("vm", " eth "), ("x", None), ("eth", None)) == [2, 0, 1]
    # What is no row is left where it is, for the row loop to refuse.
    assert _import_order([7, None, {"name": 3}, {"port_template_name": 3}, "x"]) == [0, 1, 2, 3, 4]
