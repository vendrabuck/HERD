"""A device import that names the template it was made from (INV-BULK-34), through the real
route: a row is written only on that template, and only while it is as its sender read it.

SQLite has one writer at a time and no row locks, so a change that arrives while a row is
being written is in `test_bulk_template_read_live_pg.py`.
"""

import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.services import bulk_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-0000000000aa", "username": "importer", "role": "admin"}
READ_AT = datetime(2026, 12, 1, 10, 0, 0, 123456)
VERSION = "2026-12-01T10:00:00.123456Z"
A_MICROSECOND = timedelta(microseconds=1)
SECTIONS = [
    {
        "name": "Site",
        "fields": [
            {"key": "rack", "label": "Rack", "type": "string", "required": True},
            {"key": "unit", "label": "Unit", "type": "number", "default": 7},
        ],
    }
]
CHANGED = (
    "the row names template 'Leaf', and the template that was read for it was changed since; "
    "plan the row again on the template as it is now"
)
GONE = (
    "the row names template 'Leaf', and the template that was read for it does not exist any "
    "more; plan the row again on another template"
)
ANOTHER = (
    "the row names template {name!r}, which is not the template that was read for it; plan the "
    "row again on the template it names"
)


async def _get_db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def leaf():
    """The id of the template `Leaf`, beside another of the same fields, `Spine`. The device
    `old` is on `Leaf`."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        driver = DriverPackage(
            name="drv",
            filename="d.zip",
            storage_key="d",
            size_bytes=1,
            sha256="0",
            uploaded_by="x",
            connection_type="L2",
        )
        db.add_all([driver, DeviceGroup(name="No Pool")])
        await db.flush()
        made = [
            DeviceTemplate(
                name=name,
                driver_id=driver.id,
                vendor="v",
                model="m",
                sections=SECTIONS,
                updated_at=READ_AT,
            )
            for name in ("Leaf", "Spine")
        ]
        db.add_all(made)
        await db.flush()
        db.add(
            Device(
                name="old",
                template_id=made[0].id,
                topology_type="PHYSICAL",
                field_data={"rack": "r0", "unit": 1},
            )
        )
        await db.commit()
        leaf = made[0].id
    yield leaf
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client(leaf):
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _row(name: str, **cells) -> dict:
    return {
        "name": name,
        "template_name": "Leaf",
        "topology_type": "PHYSICAL",
        "field_data": {"rack": "r1"},
        **cells,
    }


def _file(rows: list[dict], fmt: str) -> bytes:
    if fmt == "json":
        return json.dumps(rows).encode()
    out = io.StringIO()
    writer = csv.DictWriter(out, bulk_service.DEVICE_CSV_COLUMNS)
    writer.writeheader()
    for row in rows:
        writer.writerow({**row, "field_data": json.dumps(row["field_data"])})
    return out.getvalue().encode()


async def _import(client, rows, fmt="json", **params):
    files = {"file": (f"devices.{fmt}", _file(rows, fmt))}
    return await client.post("/devices/import", params={"format": fmt, **params}, files=files)


def _read(template_id, version: str = VERSION) -> dict[str, str]:
    return {"template_id": str(template_id), "template_updated_at": version}


def _ends(resp) -> list[tuple[str, str | None]]:
    assert resp.status_code == 200, resp.text
    return [(row["action"], row["reason"]) for row in resp.json()["rows"]]


async def _devices() -> dict[str, dict]:
    """What is stored of each device, but for what no two of them share."""
    async with SessionLocal() as db:
        found = (await db.execute(select(Device.__table__))).mappings()
        own = {"id", "created_at", "updated_at"}
        return {row["name"]: {k: v for k, v in row.items() if k not in own} for row in found}


async def _change(template_id, **values) -> None:
    async with SessionLocal() as db:
        where = DeviceTemplate.id == template_id
        values = {"updated_at": READ_AT + A_MICROSECOND, **values}
        await db.execute(update(DeviceTemplate).where(where).values(**values))
        await db.commit()


ROWS = [_row("a"), _row("old", field_data={"rack": "r9"}), _row("b", field_data={})]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("create_only", [False, True])
async def test_a_file_made_from_the_template_as_it_is_gets_the_report_it_always_got(
    client, leaf, fmt, dry_run, create_only
):
    """The same answer, byte for byte, and the same devices, as the file without the values."""
    answers, stored = [], []
    for params in ({}, _read(leaf)):
        resp = await _import(client, ROWS, fmt, dry_run=dry_run, create_only=create_only, **params)
        assert resp.status_code == 200
        answers.append(resp.content)
        stored.append(await _devices())
        async with SessionLocal() as db:
            for device in (await db.execute(select(Device))).unique().scalars():
                if device.name == "old":
                    device.field_data, device.modified_by = {"rack": "r0", "unit": 1}, None
                    device.modified_by_name = None
                else:
                    await db.delete(device)
            await db.commit()
    assert answers[0] == answers[1] and stored[0] == stored[1]
    assert len(stored[0]) == (1 if dry_run else 2)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("create_only", [False, True])
@pytest.mark.parametrize(
    "values",
    [
        {"name": "Leaf 2"},
        {"sections": [{"name": "Site", "fields": [{**SECTIONS[0]["fields"][0], "label": "x"}]}]},
        {"description": "x"},
    ],
    ids=["renamed", "a label", "its description"],
)
async def test_a_row_whose_template_changed_since_is_refused(
    client, leaf, values, create_only, dry_run
):
    """Whatever changed, and under whatever name it is now: also a row that would update."""
    before = await _devices()
    await _change(leaf, **values)
    rows = [_row("a"), _row("old", field_data={"rack": "r9"})]
    resp = await _import(client, rows, dry_run=dry_run, create_only=create_only, **_read(leaf))
    taken = "Device with name 'old' already exists"
    assert _ends(resp) == [("reject", CHANGED), ("reject", taken if create_only else CHANGED)]
    assert await _devices() == before


@pytest.mark.parametrize("version", ["2026-12-01T10:00:00.123455Z", "2026-12-01T10:00:00.123Z"])
async def test_a_version_that_is_almost_the_stored_one_is_another(client, leaf, version):
    assert _ends(await _import(client, [_row("a")], **_read(leaf, version))) == [
        ("reject", CHANGED)
    ]


async def test_the_version_is_an_instant_in_any_zone(client, leaf):
    version = "2026-12-01T12:00:00.123456+02:00"
    assert _ends(await _import(client, [_row("a")], **_read(leaf, version))) == [("create", None)]


async def test_the_version_is_what_the_template_s_own_answer_says(client, leaf):
    """As PostgreSQL answers it, with its zone: SQLite gives a stored time back without."""
    answer = (await client.get(f"/templates/{leaf}")).json()
    version = datetime.fromisoformat(answer["updated_at"]).replace(tzinfo=timezone.utc)
    read = _read(answer["id"], version.isoformat())
    assert _ends(await _import(client, [_row("a")], **read)) == [("create", None)]


@pytest.mark.parametrize("is_replaced", [False, True])
async def test_a_row_whose_template_is_gone_is_refused(client, leaf, is_replaced):
    """Also when another template has its name by now, with the same fields and version."""
    async with SessionLocal() as db:
        await db.delete(
            (await db.execute(select(Device).where(Device.name == "old"))).unique().scalar_one()
        )
        await db.commit()
    assert (await client.delete(f"/templates/{leaf}")).status_code == 204
    if is_replaced:
        async with SessionLocal() as db:
            spine = select(DeviceTemplate.id).where(DeviceTemplate.name == "Spine")
            await _change((await db.execute(spine)).scalar_one(), name="Leaf", updated_at=READ_AT)
    assert _ends(await _import(client, [_row("a")], **_read(leaf))) == [("reject", GONE)]
    assert await _devices() == {}


async def test_a_row_that_names_another_template_is_refused_and_the_others_are_not(client, leaf):
    rows = [_row("a", template_name="Spine"), _row("b"), _row("c", template_name="None such")]
    assert _ends(await _import(client, rows, **_read(leaf))) == [
        ("reject", ANOTHER.format(name="Spine")),
        ("create", None),
        ("reject", ANOTHER.format(name="None such")),
    ]
    assert set(await _devices()) == {"old", "b"}


@pytest.mark.parametrize("is_gone", [False, True], ids=["changed", "gone"])
async def test_a_reason_never_says_that_the_template_a_row_names_is_the_one_read(
    client, leaf, is_gone
):
    """`Spine` is as it was, and the reason of a row that names it says that of `Leaf`, not of
    `Spine`: the id and the version are judged before the name."""
    await _change(leaf, description="x")
    read = _read(uuid.uuid4() if is_gone else leaf)
    [(action, reason)] = _ends(await _import(client, [_row("a", template_name="Spine")], **read))
    its = "does not exist any more" if is_gone else "was changed since"
    assert action == "reject"
    assert reason.startswith(
        f"the row names template 'Spine', and the template that was read for it {its};"
    )


async def test_the_other_refusals_of_a_row_stay_what_they_were(client, leaf):
    rows = [
        _row(""),
        _row("a", template_name=""),
        _row("a", topology_type=None),
        _row("a", field_data={"rack": "r1", "nope": 1}),
        _row("a", field_data={}),
        _row("old", template_name="Spine"),
    ]
    plain = _ends(await _import(client, rows))
    assert [action for action, _ in plain] == ["reject"] * 6
    named = _ends(await _import(client, rows, **_read(leaf)))
    assert named[:5] == plain[:5]
    assert named[5] == ("reject", ANOTHER.format(name="Spine"))


@pytest.mark.parametrize("at", [1, 2, 3])
async def test_a_change_between_two_rows_refuses_every_row_after_it(client, leaf, monkeypatch, at):
    real = bulk_service._import_device_row

    async def row(db, index, *args):
        if index == at:
            await _change(leaf, sections=[])
        return await real(db, index, *args)

    monkeypatch.setattr(bulk_service, "_import_device_row", row)
    resp = await _import(client, [_row(f"d{i}") for i in range(4)], **_read(leaf))
    assert _ends(resp) == [("create", None)] * at + [("reject", CHANGED)] * (4 - at)
    assert (resp.json()["created"], resp.json()["rejected"]) == (at, 4 - at)
    assert set(await _devices()) == {"old", *(f"d{i}" for i in range(at))}


@pytest.mark.parametrize(
    "params, where",
    [
        ({"template_id": str(uuid.uuid4())}, None),
        ({"template_updated_at": VERSION}, None),
        ({"template_id": "x", "template_updated_at": VERSION}, "template_id"),
        (_read(uuid.uuid4(), "2026-12-01T10:00:00.123456"), "template_updated_at"),
        (_read(uuid.uuid4(), "yesterday"), "template_updated_at"),
    ],
    ids=["id alone", "version alone", "no id", "no zone", "no time"],
)
async def test_values_that_name_no_state_of_a_template_refuse_the_request(
    client, leaf, params, where
):
    """Nothing is written: a sender who means to have the rows judged never gets them written
    without it."""
    before = await _devices()
    resp = await _import(client, [_row("a")], **params)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    if where is None:
        assert detail == (
            "template_id and template_updated_at name one state of a template: give both, or "
            "neither"
        )
    else:
        assert [part["loc"] for part in detail] == [["query", where]]
    assert await _devices() == before


async def test_the_first_and_the_last_instant_are_only_other_versions(client, leaf):
    for version in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
        resp = await _import(client, [_row("a")], **_read(leaf, version))
        assert _ends(resp) == [("reject", CHANGED)]


async def test_the_judgment_costs_one_read_for_each_row_and_nothing_without_the_values(
    client, leaf
):
    """The same statements in the same order but for one `SELECT` before each row's own."""
    sent: list[str] = []
    event.listen(
        engine.sync_engine, "before_cursor_execute", lambda _c, _u, text, *_: sent.append(text)
    )
    asked = []
    for params in ({}, _read(leaf)):
        sent.clear()
        rows = [_row(f"{len(params)}{i}") for i in range(5)]
        assert _ends(await _import(client, rows, **params)) == [("create", None)] * 5
        asked.append(list(sent))
    more = list(asked[1])
    for text in asked[0]:
        more.remove(text)
    assert len(more) == 5 and len(set(more)) == 1 and "device_templates" in more[0]
