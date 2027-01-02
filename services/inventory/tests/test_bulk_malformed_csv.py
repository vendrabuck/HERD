"""A device or template CSV that is not well formed is refused whole, through the real
routes, and nothing is stored (issue #2611).

Before it was refused, the file was read as other rows than it holds: after a quotation mark
left open the rest of it was stored in one cell, and the report counted one row. Every
refusal here compares every row of every table, for a dry run and a commit."""

import csv
import io
import json
import random
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.template import DeviceTemplate
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import add_device, add_driver, add_template

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
ADMIN = {"sub": "00000000-0000-0000-0000-0000000000aa", "username": "importer", "role": "admin"}
KINDS = ("devices", "templates")

OPEN = "a quotation mark is opened and not closed"
SPACE = "a space or a tab stands before the quotation mark that opens a cell"
BROKEN = "a carriage return inside it breaks it in two"
LONG = "it has text in more cells than the header line has"


def _after(line: int) -> str:
    return (
        f"text follows a closing quotation mark on line {line}, "
        "so a mark is missing or in the wrong place"
    )


async def _get_db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    """The routes over a database with the default group, the driver `Drv`, and the template
    `Base` on it."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with SessionLocal() as db:
        db.add(DeviceGroup(name="No Pool"))
        await db.commit()
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.template_service.refuse_while_live_rows", new=AsyncMock()),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            await add_template(ac, "Base", await add_driver(ac, "Drv"))
            yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _tables() -> dict[str, list[dict]]:
    async with SessionLocal() as db:
        return {
            table.name: sorted(
                (dict(row) for row in (await db.execute(select(table))).mappings()), key=repr
            )
            for table in Base.metadata.sorted_tables
        }


async def _post(client, kind: str, body: bytes, fmt: str = "csv", dry_run: bool = False, **more):
    return await client.post(
        f"/{kind}/import",
        params={"format": fmt, "dry_run": str(dry_run).lower(), **more},
        files={"file": (f"x.{fmt}", io.BytesIO(body), "text/plain")},
    )


async def _export(client, kind: str, fmt: str) -> bytes:
    resp = await client.get(f"/{kind}/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    return resp.content


async def _assert_refused(client, kind: str, text: str, line: int, why: str, **more) -> None:
    before = await _tables()
    for dry_run in (True, False):
        resp = await _post(client, kind, text.encode(), dry_run=dry_run, **more)
        assert resp.status_code == 422, resp.text
        assert resp.json() == {
            "detail": f"Invalid CSV: the row that begins on line {line} could not be read: {why}. "
            "Nothing was imported; fix the file and retry"
        }
        assert await _tables() == before


HEADER = {
    "devices": "name,template_name,topology_type,poll_interval_seconds",
    "templates": "name,template_type,vendor,description",
}
GOOD = {"devices": "{},Base,PHYSICAL,60", "templates": "{},port,Acme,good"}
# A third row with a slip: the cells after its name, the line the reason names, the reason.
SLIPS = {
    "a mark left open": (',"Base,PHYSICAL,60', 3, OPEN),
    "a mark left open before a quoted cell": (',"Base,PHYSICAL,"60"', 3, _after(3)),
    "a mark left open in the last cell": (',Base,PHYSICAL,"60', 3, OPEN),
    "text after a mark": (',"Base"x,PHYSICAL,60', 3, _after(3)),
    "a mark not written twice": (',Base,PHYSICAL,"19" rack"', 3, _after(3)),
    "a space before a mark": (', "Base",PHYSICAL,60', 3, SPACE),
    "a carriage return in a cell": (",Ba\rse,PHYSICAL,60", 3, BROKEN),
    "a comma in a cell": (",Base,PHYSICAL,6,0", 3, LONG),
}


@pytest.mark.parametrize("last", [False, True], ids=["rows_after_it", "last_row"])
@pytest.mark.parametrize("slip", SLIPS)
@pytest.mark.parametrize("kind", KINDS)
async def test_one_slip_refuses_the_file_and_stores_no_row_of_it(client, kind, slip, last):
    """The rows before the slip, and those after it, are good."""
    cells, line, why = SLIPS[slip]
    rows = [GOOD[kind].format("before"), "broken" + cells]
    rows += [] if last else [GOOD[kind].format("after")]
    await _assert_refused(client, kind, "\n".join([HEADER[kind], *rows]) + "\n", line, why)
    await _assert_refused(
        client, kind, "\n".join([HEADER[kind], *rows]), line, why, create_only="true"
    )


async def test_the_same_rows_without_the_slip_are_imported(client):
    rows = [HEADER["devices"], *map(GOOD["devices"].format, ("before", '"a\r\n""b"", c"'))]
    resp = await _post(client, "devices", "\n".join(rows).encode())
    assert [(row["action"], row["identity"]) for row in resp.json()["rows"]] == [
        ("create", "before"),
        ("create", 'a\r\n"b", c'),
    ]


async def test_the_issues_template_file_is_refused(client):
    """Its first description opens a mark and does not close it. It was stored with the
    second row's text in it, and the report said `total 1`."""
    sections = json.dumps([{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}])
    quoted = '"' + sections.replace('"', '""') + '"'
    lines = [
        "name,template_type,driver_name,vendor,model,sections,description",
        f'T1,device,Drv,Acme,M1,{quoted},"the first',
        f"T2,device,Drv,Acme,M2,{quoted},the second",
    ]
    # The open cell ends at the mark before T2's sections, and their text follows it.
    await _assert_refused(client, "templates", "\n".join(lines) + "\n", 2, _after(3))
    lines[1] = lines[1].replace('"the', "the")
    resp = await _post(client, "templates", ("\n".join(lines) + "\n").encode())
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
        ("create", "T1"),
        ("create", "T2"),
    ]


LETTERS = "ab1 ,\"'\n\r\t;=-\u00e9\u2028\U0001f5a7"


async def _without_stamps(client) -> dict[str, list[dict]]:
    """Every stored column of the devices and templates but the ids and the times."""
    out = {}
    async with SessionLocal() as db:
        templates = {t.id: t.name for t in (await db.execute(select(DeviceTemplate))).scalars()}
    for kind, name in (("devices", "devices"), ("templates", "device_templates")):
        rows = (await _tables())[name]
        for row in rows:
            row["template_id"] = templates.get(row.get("template_id"))
            for stamp in ("id", "created_at", "updated_at"):
                row.pop(stamp, None)
        out[kind] = sorted(rows, key=lambda row: row["name"])
    return out


@pytest.mark.parametrize("seed", range(4))
async def test_an_export_of_any_text_is_read_back_as_it_was(client, seed):
    """Names, texts, and field values of any of the characters that mean something to CSV.
    The exports as they are, with a byte order mark, without their last line end, and written
    anew under each line end and quoting, each into an emptied database: what is stored is
    what was."""
    chosen = random.Random(f"devices {seed}")

    def text(n: object) -> str:
        return f"{chosen.choice(LETTERS)}{n}{''.join(chosen.choices(LETTERS, k=5))}"

    driver = await add_driver(client, "Drv 2")
    for n in range(6):
        more = {"poll_interval_seconds": 60 + n, "exclusive": bool(n % 2)}
        template = await add_template(client, text(n), driver, text("t"), **more)
        made = await add_device(client, text(f"d{n}"), template["id"], n)
        resp = await client.put(f"/devices/{made['id']}", json={"field_data": {"k": text("v")}})
        assert resp.status_code == 200, resp.text
    stored = await _without_stamps(client)
    exported = {kind: await _export(client, kind, "csv") for kind in KINDS}

    def files(kind: str) -> list[bytes]:
        table = list(csv.reader(io.StringIO(exported[kind].decode(), newline="")))
        out = [exported[kind], b"\xef\xbb\xbf" + exported[kind]]
        out.append(exported[kind].removesuffix(b"\r\n"))
        for ending in ("\r\n", "\n", "\r"):
            for quoting in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL):
                text = io.StringIO(newline="")
                csv.writer(text, lineterminator=ending, quoting=quoting).writerows(table)
                out.append(text.getvalue().encode())
        return out

    for templates, devices in zip(files("templates"), files("devices"), strict=True):
        async with SessionLocal() as db:
            for model in (DeviceGroupDevice, Device, DeviceTemplate):
                await db.execute(delete(model))
            await db.commit()
        for kind, content in (("templates", templates), ("devices", devices)):
            report = (await _post(client, kind, content)).json()
            assert {row["action"] for row in report["rows"]} == {"create"}, report
        again = await _without_stamps(client)
        for kind in KINDS:
            for row, was in zip(again[kind], stored[kind], strict=True):
                # Who changed a row last is no part of a file.
                changed = {key for key in row if row[key] != was[key]}
                assert changed <= {"modified_by", "modified_by_name"}, (kind, row, was)
            assert await _export(client, kind, "csv") == exported[kind]
