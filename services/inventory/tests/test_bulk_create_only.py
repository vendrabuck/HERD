"""The create-only mode of the device import (issue #2591) and of the template import
(issue #2609), through the real routes.

`CASES` holds, for each of the two, a table over the kinds of row a file can hold. Each
entry gives the file's rows and, for each row, what comes of it with the mode and without
it. The table is run for a dry run and a commit, as JSON and as CSV, and each run asserts
the whole answer, byte for byte, and every row of every table afterwards. The answers
without the mode are the ones the import gave before it had one.
"""

import csv
import io
import json
import uuid
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.template import DeviceTemplate
from app.services import bulk_service, template_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import (
    NAMES,
    add_device,
    add_driver,
    add_hypervisor,
    add_template,
    before_blank_names_were_refused,
)

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-0000000000aa", "username": "importer", "role": "admin"}
SEEDER = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
KINDS = ("devices", "templates")
COLUMNS = {
    "devices": bulk_service.DEVICE_CSV_COLUMNS,
    "templates": bulk_service.TEMPLATE_CSV_COLUMNS,
}
# The table each kind is stored in, and the tables an import of it may write.
TABLE = {"devices": "devices", "templates": "device_templates"}
WRITES = {"devices": {"devices", "device_group_devices"}, "templates": {"device_templates"}}
# Long before any write of a test: SQLite's clock has whole seconds, so an update right
# after the create would otherwise leave `updated_at` as it was.
SEEDED_AT = datetime(2020, 1, 1)
# Every value differs from every seeded device's.
DEVICE = {
    "template_name": "Base",
    "topology_type": "CLOUD",
    "status": "MAINTENANCE",
    "field_data": {"k": "from the file"},
    "poll_interval_seconds": 999,
}
# Every value but the type differs from every seeded template's.
PORT_TEMPLATE = {
    "template_type": "port",
    "exclusive": False,
    "icon": "from the file",
    "description": "from the file",
    "vendor": "from the file",
    "model": "from the file",
    "part_number": "from the file",
    "sections": [{"name": "F", "fields": [{"key": "f", "label": "F", "type": "string"}]}],
    "poll_interval_seconds": 999,
}
DEVICE_TEMPLATE = {**PORT_TEMPLATE, "template_type": "device", "driver_name": "Drv 2"}
DYNAMIC_TEMPLATE = {
    **PORT_TEMPLATE,
    "template_type": "dynamic",
    "driver_name": "Recipe 2",
    "hypervisor_name": "hv 2",
}
ROW = {"devices": DEVICE, "templates": DEVICE_TEMPLATE}


async def _get_db():
    async with SessionLocal() as session:
        yield session


async def _tables() -> dict[str, list[dict]]:
    """Every column of every row of every table, a table's rows in a fixed order."""
    async with SessionLocal() as db:
        return {
            table.name: sorted(
                (dict(row) for row in (await db.execute(select(table))).mappings()), key=repr
            )
            for table in Base.metadata.sorted_tables
        }


@pytest.fixture
async def client():
    """The routes over a database that holds devices `X`, `Y ` and one named by two
    blanks (all on template `Base`), device templates of the same three names, a port
    template `Port`, a dynamic template `Dynamic`, a device template `Other`, and the
    default group."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with SessionLocal() as db:
        db.add(DeviceGroup(name="No Pool"))
        await db.commit()
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.driver_service.delete_object"),
        # Execution's answer about a dynamic template's instances: none.
        patch("app.services.template_service.refuse_while_live_rows", new=AsyncMock()),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            driver = await add_driver(ac, "Drv")
            base = await add_template(ac, "Base", driver)
            await add_template(ac, "Other", driver)
            for n, name in enumerate(("X", "Y ", "  ")):
                await add_device(ac, name, base["id"], n)
            for name in ("X", "Y ", "  "):
                await add_template(ac, name, driver, poll_interval_seconds=60)
            port = {"template_type": "port"}
            await add_template(ac, "Port", None, poll_interval_seconds=60, **port)
            dynamic = {"template_type": "dynamic", "hypervisor_id": await _hypervisor("hv")}
            recipe = await add_driver(ac, "Recipe", "Hypervisor")
            await add_template(ac, "Dynamic", recipe, poll_interval_seconds=60, **dynamic)
            await add_driver(ac, "Drv 2")
            await add_driver(ac, "Recipe 2", "Hypervisor")
            await _hypervisor("hv 2")
            async with SessionLocal() as db:
                for model in (Device, DeviceTemplate):
                    seeded = {"created_by": SEEDER, "modified_by": SEEDER, "updated_at": SEEDED_AT}
                    await db.execute(update(model).values(seeded))
                await db.commit()
            yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _hypervisor(name: str) -> str:
    return await add_hypervisor(SessionLocal, name)


def _file(kind: str, items: list[dict], fmt: str) -> bytes:
    if fmt == "json":
        return json.dumps(items).encode()
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS[kind])
    writer.writeheader()
    for item in items:
        cells = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in item.items()}
        writer.writerow(cells)
    return out.getvalue().encode()


async def _post(client, kind: str, body: bytes, fmt: str, dry_run: bool = False, **params):
    return await client.post(
        f"/{kind}/import",
        params={"format": fmt, "dry_run": str(dry_run).lower(), **params},
        files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
    )


def _taken(name: str) -> str:
    return f"Device with name '{name}' already exists"


def _template_taken(name: str) -> str:
    return f"Template with name '{name}' already exists"


TAKEN = {"devices": _taken, "templates": _template_taken}


def _differs(written: str, stored: str, kind: str, advice: str) -> str:
    return (
        f"no {kind} is named {written!r}, but one is named {stored!r}, and the names differ "
        f"only by a space at the start or end; {advice}"
    )


def _differs_today(written: str, stored: str, kind: str = "device") -> str:
    advice = f"correct the name to update {stored!r}, or give a new {kind} another name"
    return _differs(written, stored, kind, advice)


def _differs_create_only(written: str, stored: str, kind: str = "device") -> str:
    return _differs(written, stored, kind, f"give a new {kind} another name")


NO_NAME = "missing required field: name"
NO_TEMPLATE = "missing required field: template_name"
NO_TYPE = "missing required field: topology_type"
UNKNOWN_TEMPLATE = "template not found by name: 'Nope'"
OTHER_TEMPLATE = (
    "the device is on template 'Base' and the row names 'Other'; "
    "an import cannot move a device to another template"
)
BAD_TYPE = "topology_type: Input should be 'PHYSICAL' or 'CLOUD'"
BAD_POLL = "poll_interval_seconds: must be a whole number"
BAD_CELL = "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
BAD_KEY = "Unknown fields: zz"
NUL_NAME = "name: Value holds a NUL character, which no database column takes"
UNKNOWN_DRIVER = "driver not found by name: 'Nope'"
UNKNOWN_HYPERVISOR = "hypervisor not found by name: 'Nope'"
NO_DRIVER = "row: Value error, Device templates must have a driver"
NO_SECTION = "row: Value error, At least one section is required"
BAD_TEMPLATE_TYPE = "template_type: Input should be 'device', 'port' or 'dynamic'"
BAD_EXCLUSIVE = "exclusive: must be true, yes, y, or 1, or else false, no, n, or 0"
BAD_VENDOR = "vendor: String should have at most 255 characters"
NOT_A_RECIPE = "Device templates cannot use a Hypervisor-type driver"
OTHER_TYPE = (
    "the template is of type 'device' and the row says 'port'; "
    "an import cannot change a template's type"
)

# The row's name, what it changes of its kind's ROW, its outcome without the mode, and its
# outcome with it (None: the same). An outcome is `create`, `update`, or a reject reason.
DEVICE_CASES = {
    "a new name": [("N", {}, "create", None)],
    "a stored name": [("X", {}, "update", _taken("X"))],
    "new and stored names": [
        ("N", {}, "create", None),
        ("X", {}, "update", _taken("X")),
        ("M", {}, "create", None),
    ],
    "a name repeated in the file": [
        ("N", {}, "create", None),
        ("N", {"topology_type": "PHYSICAL"}, "update", _taken("N")),
    ],
    "a name repeated after a refused row": [
        ("N", {"topology_type": ""}, NO_TYPE, None),
        ("N", {}, "create", None),
        ("N", {}, "update", _taken("N")),
    ],
    "a name repeated in a row wrong in another way": [
        ("N", {}, "create", None),
        ("N", {"template_name": "Nope"}, UNKNOWN_TEMPLATE, _taken("N")),
        ("N", {"poll_interval_seconds": "abc"}, BAD_POLL, _taken("N")),
    ],
    "a space at the end": [
        ("X ", {}, _differs_today("X ", "X"), _differs_create_only("X ", "X")),
        ("Y ", {}, "update", _taken("Y ")),
        ("Y", {}, "create", None),
        (" N", {}, "create", None),
        ("N", {}, "create", None),
        ("N ", {}, _differs_today("N ", "N"), _differs_create_only("N ", "N")),
    ],
    "another case": [("x", {}, "create", None)],
    "nothing but blanks": [
        ("  ", {}, "update", _taken("  ")),
        ("   ", {}, NO_NAME, None),
        ("", {}, NO_NAME, None),
    ],
    "a stored name in a row wrong in another way": [
        ("X", {"template_name": "Nope"}, UNKNOWN_TEMPLATE, _taken("X")),
        ("X", {"template_name": ""}, NO_TEMPLATE, _taken("X")),
        ("X", {"template_name": "Other"}, OTHER_TEMPLATE, _taken("X")),
        ("X", {"topology_type": "MOON"}, BAD_TYPE, _taken("X")),
        ("X", {"poll_interval_seconds": "abc"}, BAD_POLL, _taken("X")),
        ("X", {"field_data": "{oops"}, BAD_CELL, _taken("X")),
        ("X", {"field_data": {"zz": 1}}, BAD_KEY, _taken("X")),
    ],
    "a stored name in a row wrong in two ways": [
        ("X", {"template_name": "Nope", "topology_type": "MOON"}, UNKNOWN_TEMPLATE, _taken("X")),
        ("X", {"template_name": "Other", "topology_type": "MOON"}, OTHER_TEMPLATE, _taken("X")),
        ("X", {"template_name": "Other", "field_data": "{oops"}, BAD_CELL, _taken("X")),
    ],
    "a new name in a wrong row": [
        ("N", {"template_name": "Nope", "topology_type": "MOON"}, UNKNOWN_TEMPLATE, None),
        ("N", {"template_name": ""}, NO_TEMPLATE, None),
        ("N", {"topology_type": "MOON"}, BAD_TYPE, None),
        ("N", {"topology_type": "", "poll_interval_seconds": "abc"}, BAD_POLL, None),
        ("N", {"field_data": {"zz": 1}}, BAD_KEY, None),
        ("N", {"field_data": "{oops", "poll_interval_seconds": "abc"}, BAD_CELL, None),
        ("X\0", {"template_name": "Nope"}, NUL_NAME, None),
    ],
    "no row": [],
}
TEMPLATE_CASES = {
    "a new name": [("N", {}, "create", None)],
    "a stored name": [("X", {}, "update", _template_taken("X"))],
    "every type, new and stored": [
        ("N", {}, "create", None),
        ("X", {}, "update", _template_taken("X")),
        ("NP", {**PORT_TEMPLATE, "driver_name": ""}, "create", None),
        ("Port", {**PORT_TEMPLATE, "driver_name": ""}, "update", _template_taken("Port")),
        ("ND", DYNAMIC_TEMPLATE, "create", None),
        ("Dynamic", DYNAMIC_TEMPLATE, "update", _template_taken("Dynamic")),
    ],
    "a stored name alone in its row": [
        ("X", dict.fromkeys(DYNAMIC_TEMPLATE, ""), "update", _template_taken("X"))
    ],
    "a name repeated in the file": [
        ("N", {}, "create", None),
        ("N", {"poll_interval_seconds": 998}, "update", _template_taken("N")),
    ],
    "a name repeated after a refused row": [
        ("N", {"driver_name": ""}, NO_DRIVER, None),
        ("N", {}, "create", None),
        ("N", {}, "update", _template_taken("N")),
    ],
    "a name repeated in a row wrong in another way": [
        ("N", {}, "create", None),
        ("N", {"driver_name": "Nope"}, UNKNOWN_DRIVER, _template_taken("N")),
        ("N", {"poll_interval_seconds": "abc"}, BAD_POLL, _template_taken("N")),
    ],
    "a space at the end": [
        (
            "X ",
            {},
            _differs_today("X ", "X", "template"),
            _differs_create_only("X ", "X", "template"),
        ),
        ("Y ", {}, "update", _template_taken("Y ")),
        ("Y", {}, "create", None),
        (" N", {}, "create", None),
        ("N", {}, "create", None),
        (
            "N ",
            {"driver_name": "Nope"},
            _differs_today("N ", "N", "template"),
            _differs_create_only("N ", "N", "template"),
        ),
    ],
    "another case": [("x", {}, "create", None)],
    "nothing but blanks": [
        ("  ", {}, "update", _template_taken("  ")),
        ("   ", {}, NO_NAME, None),
        ("", {}, NO_NAME, None),
    ],
    "a stored name in a row wrong in another way": [
        ("X", {"driver_name": "Nope"}, UNKNOWN_DRIVER, _template_taken("X")),
        ("X", {"driver_name": "Recipe"}, NOT_A_RECIPE, _template_taken("X")),
        ("X", {"hypervisor_name": "Nope"}, UNKNOWN_HYPERVISOR, _template_taken("X")),
        ("X", {"template_type": "port"}, OTHER_TYPE, _template_taken("X")),
        ("X", {"template_type": "switch"}, BAD_TEMPLATE_TYPE, _template_taken("X")),
        ("X", {"exclusive": "banana"}, BAD_EXCLUSIVE, _template_taken("X")),
        ("X", {"vendor": "v" * 256}, BAD_VENDOR, _template_taken("X")),
        ("X", {"sections": "{oops"}, BAD_CELL, _template_taken("X")),
        ("X", {"poll_interval_seconds": "abc"}, BAD_POLL, _template_taken("X")),
    ],
    "a stored name in a row wrong in two ways": [
        (
            "X",
            {"driver_name": "Nope", "template_type": "port"},
            UNKNOWN_DRIVER,
            _template_taken("X"),
        ),
        (
            "X",
            {"hypervisor_name": "Nope", "sections": "{oops"},
            UNKNOWN_HYPERVISOR,
            _template_taken("X"),
        ),
        (
            "X",
            {"exclusive": "banana", "poll_interval_seconds": "abc"},
            BAD_POLL,
            _template_taken("X"),
        ),
    ],
    "a stored name of another type in a wrong row": [
        ("Port", {**PORT_TEMPLATE, "driver_name": "Nope"}, UNKNOWN_DRIVER, _template_taken("Port")),
        (
            "Dynamic",
            {**DYNAMIC_TEMPLATE, "hypervisor_name": "Nope"},
            UNKNOWN_HYPERVISOR,
            _template_taken("Dynamic"),
        ),
    ],
    "a new name in a wrong row": [
        ("N", {"driver_name": "Nope", "hypervisor_name": "Nope"}, UNKNOWN_DRIVER, None),
        ("N", {"hypervisor_name": "Nope", "exclusive": "banana"}, UNKNOWN_HYPERVISOR, None),
        ("N", {"driver_name": "Recipe"}, NOT_A_RECIPE, None),
        ("N", {"template_type": "switch"}, BAD_TEMPLATE_TYPE, None),
        ("N", {"exclusive": "banana"}, BAD_EXCLUSIVE, None),
        ("N", {"sections": []}, NO_SECTION, None),
        ("N", {"sections": "{oops", "poll_interval_seconds": "abc"}, BAD_CELL, None),
        ("N", {"poll_interval_seconds": "abc", "exclusive": "banana"}, BAD_POLL, None),
        ("X\0", {"driver_name": "Nope"}, NUL_NAME, None),
    ],
    "no row": [],
}
CASES = {"devices": DEVICE_CASES, "templates": TEMPLATE_CASES}
EACH_CASE = [
    pytest.param(kind, rows, id=f"{kind}-{case}")
    for kind, cases in CASES.items()
    for case, rows in cases.items()
]


def _answer(outcomes: list[tuple[str, str]], dry_run: bool) -> bytes:
    """The whole report for each row's name and outcome."""
    actions = [o if o in ("create", "update") else "reject" for _, o in outcomes]
    report = {
        "dry_run": dry_run,
        "total": len(outcomes),
        "created": actions.count("create"),
        "updated": actions.count("update"),
        "skipped": 0,
        "rejected": actions.count("reject"),
        "rows": [
            {
                "row": row,
                "action": action,
                "identity": None if outcome == NO_NAME else name,
                "reason": outcome if action == "reject" else None,
            }
            for row, ((name, outcome), action) in enumerate(zip(outcomes, actions, strict=True))
        ],
    }
    return json.dumps(report, separators=(",", ":"), ensure_ascii=False).encode()


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("mode", [None, "false", "true"], ids=["no-mode", "off", "create-only"])
@pytest.mark.parametrize("kind, rows", EACH_CASE)
async def test_each_kind_of_row_has_its_exact_answer_and_leaves_exactly_its_writes(
    client, kind, rows, mode, fmt, dry_run
):
    before = await _tables()
    outcomes = [
        (name, only if mode == "true" and only is not None else today)
        for name, _, today, only in rows
    ]
    items = [{"name": name, **ROW[kind], **changes} for name, changes, _, _ in rows]

    params = {} if mode is None else {"create_only": mode}
    resp = await _post(client, kind, _file(kind, items, fmt), fmt, dry_run, **params)

    assert resp.status_code == 200, resp.text
    assert resp.content == _answer(outcomes, dry_run)
    if mode == "true":
        assert resp.json()["updated"] == 0
    after = await _tables()
    if dry_run:
        assert after == before
        return
    created = {name for name, outcome in outcomes if outcome == "create"}
    updated = {name for name, outcome in outcomes if outcome == "update"}
    assert {t: r for t, r in after.items() if t not in WRITES[kind]} == {
        t: r for t, r in before.items() if t not in WRITES[kind]
    }
    old = {row["name"]: row for row in before[TABLE[kind]]}
    new = {row["name"]: row for row in after[TABLE[kind]]}
    assert set(new) == set(old) | created
    for name in set(old) - updated:
        assert new[name] == old[name]
    written = {item["name"]: item for item in items}
    column = {"devices": "field_data", "templates": "description"}[kind]
    for name in created | updated:
        assert new[name][column] == (written[name][column] or old[name][column])
    importer = uuid.UUID(ADMIN["sub"])
    for name in new:
        assert new[name]["created_by"] == (importer if name in created else SEEDER)
    if kind == "templates":
        return
    # A new device joins the default group; nothing else joins or leaves one.
    joined = [
        row for row in after["device_group_devices"] if row not in before["device_group_devices"]
    ]
    assert {row["device_id"] for row in joined} == {new[name]["id"] for name in created}
    assert len(after["device_group_devices"]) == len(before["device_group_devices"]) + len(created)


async def _stored_templates() -> dict[str, dict]:
    return {row["name"]: row for row in (await _tables())["device_templates"]}


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_the_mode_leaves_every_column_of_a_template_that_an_import_writes(client, fmt):
    """The same file with the mode and then without it. The columns are read from the
    model: one added later fails here until a row of this file changes it, or it is named
    below as one that no import writes."""
    columns = {column.name for column in DeviceTemplate.__table__.columns}
    never_updated = {"id", "name", "template_type", "created_at", "created_by"}
    rows = {
        "X": DEVICE_TEMPLATE,
        "Y ": DEVICE_TEMPLATE,
        "  ": DEVICE_TEMPLATE,
        "Port": PORT_TEMPLATE,
        "Dynamic": {**DYNAMIC_TEMPLATE, "port_template_name": "Port"},
    }
    body = _file("templates", [{"name": name, **row} for name, row in rows.items()], fmt)
    before = await _stored_templates()
    assert all(set(row) == columns for row in before.values())

    for dry_run in (True, False):
        resp = await _post(client, "templates", body, fmt, dry_run, create_only="true")
        assert resp.content == _answer([(name, _template_taken(name)) for name in rows], dry_run)
        assert await _stored_templates() == before
    template_service.refuse_while_live_rows.assert_not_awaited()

    resp = await _post(client, "templates", body, fmt)
    assert resp.content == _answer([(name, "update") for name in rows], False)
    after = await _stored_templates()
    changed = {c for name in rows for c in columns if after[name][c] != before[name][c]}
    assert changed == columns - never_updated


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("kind", KINDS)
async def test_the_judgment_of_a_name_and_its_insert_agree(client, monkeypatch, kind, dry_run):
    """Over names that a reading of them could take for one another, half of them stored:
    the insert alone, with the judgment taken out, refuses exactly the names the judgment
    refuses, with the same sentence."""
    model = {"devices": Device, "templates": DeviceTemplate}[kind]
    stored = NAMES[::2]
    seeded = [{"name": name, **ROW[kind]} for name in stored]
    with before_blank_names_were_refused():
        assert (await _post(client, kind, _file(kind, seeded, "json"), "json")).status_code == 200
        async with SessionLocal() as db:
            held = set((await db.execute(select(model.name))).scalars())
        items = [{"name": name, **ROW[kind]} for name in NAMES]
        body = _file(kind, items, "json")

        async def no_refusal(*_args):
            return None

        # The refusal of a name that only its outer spaces keep from a stored one is a rule
        # of the import, not of the index, and it reads the names stored so far.
        monkeypatch.setattr(bulk_service, "_name_refusal", no_refusal)
        judged = await _post(client, kind, body, "json", True, create_only="true")
        monkeypatch.setattr(bulk_service, "_create_only_refusal", no_refusal)
        inserted = await _post(client, kind, body, "json", dry_run, create_only="true")
    assert judged.json()["rows"] == inserted.json()["rows"]
    outcomes = {r["identity"]: r["reason"] for r in judged.json()["rows"]}
    assert outcomes == {name: TAKEN[kind](name) if name in held else None for name in NAMES}
    assert 0 < len(held & set(NAMES)) < len(NAMES)


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_create_only_dry_run_reports_what_the_commit_then_does(client, kind, fmt):
    """Row for row on the same data (INV-BULK-18), over every kind of row in one file."""
    items = [
        {"name": n, **ROW[kind], **changes}
        for rows in CASES[kind].values()
        for n, changes, _, _ in rows
    ]
    body = _file(kind, items, fmt)
    rehearsed = (await _post(client, kind, body, fmt, dry_run=True, create_only="true")).json()
    committed = (await _post(client, kind, body, fmt, create_only="true")).json()
    assert rehearsed.pop("dry_run") is True
    assert committed.pop("dry_run") is False
    assert rehearsed == committed
    assert committed["created"] > 0 and committed["rejected"] > 0
    assert committed["updated"] == 0


SHAPE = "JSON import must be a list of records or an object with an 'items' list"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("mode", [None, "false", "true"], ids=["no-mode", "off", "create-only"])
@pytest.mark.parametrize(
    "body, fmt, status, answer",
    [
        (b'{"devices": []}', "json", 422, {"detail": SHAPE}),
        (b'{"items": {}}', "json", 422, {"detail": "'items' must be a list"}),
        (b"{x", "json", 422, {"detail": f"Invalid JSON: {BAD_CELL}"}),
        (b"\xff\xfe", "csv", 422, None),
        (b'{"items": []}', "json", 200, json.loads(_answer([], False))),
        (b"", "csv", 200, json.loads(_answer([], False))),
    ],
    ids=["no-items", "items-an-object", "not-json", "not-utf-8", "no-items-in-it", "empty"],
)
async def test_a_file_that_is_no_list_of_rows_gets_the_answer_it_always_had(
    client, kind, body, fmt, status, answer, mode
):
    before = await _tables()
    params = {} if mode is None else {"create_only": mode}
    resp = await _post(client, kind, body, fmt, **params)
    assert resp.status_code == status, resp.text
    if answer is None:
        answer = {"detail": "Import file must be UTF-8 encoded; re-save it as UTF-8 and retry"}
    assert resp.json() == answer
    assert await _tables() == before


@pytest.mark.parametrize("kind", KINDS)
async def test_items_that_are_not_rows_keep_their_reasons_in_the_mode(client, kind):
    items = [1, None, {"name": 5}, {"name": None}, {"name": "X", **ROW[kind]}]
    resp = await _post(client, kind, json.dumps(items).encode(), "json", create_only="true")
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "row is not an object"),
        ("reject", "row is not an object"),
        ("reject", "name: must be a string"),
        ("reject", NO_NAME),
        ("reject", TAKEN[kind]("X")),
    ]


@pytest.mark.parametrize("value", ["maybe", "", "2", "null"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_value_that_is_no_boolean_is_a_422_that_names_the_parameter(
    client, kind, value, dry_run
):
    before = await _tables()
    body = _file(kind, [{"name": name, **ROW[kind]} for name in ("N", "X")], "json")
    resp = await _post(client, kind, body, "json", dry_run, create_only=value)
    assert resp.status_code == 422, resp.text
    assert [error["loc"] for error in resp.json()["detail"]] == [["query", "create_only"]]
    assert await _tables() == before


@pytest.mark.parametrize(
    "values, refused",
    [(["false", "true"], True), (["true", "true"], True), (["true", "false"], False)],
)
@pytest.mark.parametrize("kind", KINDS)
async def test_of_two_values_the_last_one_counts(client, kind, values, refused):
    """As for `dry_run` and `format`: the framework reads a parameter's last value."""
    body = _file(kind, [{"name": "X", **ROW[kind]}], "json")
    resp = await _post(client, kind, body, "json", create_only=values)
    assert resp.status_code == 200, resp.text
    outcome = ("reject", TAKEN[kind]("X")) if refused else ("update", None)
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [outcome]


@pytest.mark.parametrize(
    "sent",
    [
        {"params": {"Create_Only": "true"}},
        {"params": {"createOnly": "true"}},
        {"data": {"create_only": "true"}},
    ],
    ids=["another-case", "camel-case", "form-field"],
)
@pytest.mark.parametrize("kind", KINDS)
async def test_the_mode_is_read_from_the_query_under_its_exact_name_only(client, kind, sent):
    """Sent any other way it is ignored, and the import updates (docs/BULK_IMPORT_EXPORT.md)."""
    body = _file(kind, [{"name": "X", **ROW[kind]}], "json")
    file = {"file": ("d.json", io.BytesIO(body), "text/plain")}
    resp = await client.post(f"/{kind}/import", files=file, **sent)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [("update", None)]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", KINDS)
async def test_the_parameter_on_the_export_changes_nothing(client, kind, fmt):
    plain = await client.get(f"/{kind}/export", params={"format": fmt})
    marked = await client.get(f"/{kind}/export", params={"format": fmt, "create_only": "true"})
    assert marked.status_code == plain.status_code == 200
    assert marked.content == plain.content
    assert marked.headers.get("X-Export-Skipped") == plain.headers.get("X-Export-Skipped")


@pytest.mark.parametrize("kind", KINDS)
async def test_the_mode_asks_the_database_no_more_than_an_import_without_it(client, kind):
    """Counted in SELECTs on the kind's own table, one file of new names each way."""
    counts = []
    for n, mode in enumerate(("false", "true")):
        selects = []

        def note(conn, cursor, statement, *_, selects=selects):
            if statement.startswith("SELECT") and f"FROM {TABLE[kind]}" in statement:
                selects.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", note)
        try:
            items = [{"name": f"N{n}{i}", **ROW[kind]} for i in range(5)]
            body = _file(kind, items, "json")
            resp = await _post(client, kind, body, "json", create_only=mode)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", note)
        assert resp.json()["created"] == 5
        counts.append(len(selects))
    assert counts[1] == counts[0] > 0


@pytest.mark.parametrize(
    "kind, name, row",
    [
        ("devices", "X", DEVICE),
        ("devices", "Y ", DEVICE),
        ("templates", "X", DEVICE_TEMPLATE),
        ("templates", "Y ", DEVICE_TEMPLATE),
        ("templates", "Port", PORT_TEMPLATE),
        ("templates", "Dynamic", DYNAMIC_TEMPLATE),
    ],
)
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_name_taken_after_the_judgment_is_never_updated(
    client, monkeypatch, kind, name, row, dry_run
):
    """The judgment says the name is free and a stored row has it when the row is written:
    the insert refuses it with the same reason, and the stored row keeps every value. For
    a template of each type, by a row an import without the mode would update it with."""

    async def judged_free(*_args):
        return None

    monkeypatch.setattr(bulk_service, "_create_only_refusal", judged_free)
    before = await _tables()
    items = [{"name": name, **row}, {"name": "N", **row}]
    resp = await _post(
        client, kind, _file(kind, items, "json"), "json", dry_run, create_only="true"
    )
    assert resp.status_code == 200, resp.text
    assert resp.content == _answer([(name, TAKEN[kind](name)), ("N", "create")], dry_run)
    after = await _tables()
    assert [r for r in after[TABLE[kind]] if r["name"] != "N"] == before[TABLE[kind]]
    async with SessionLocal() as db:
        members = (await db.execute(select(DeviceGroupDevice.device_id))).scalars().all()
    joined = kind == "devices" and not dry_run
    assert len(members) == len(set(members)) == (4 if joined else 3)
