"""The device import's create-only mode (issue #2591), through the real route.

`CASES` is a table over the kinds of row a file can hold. Each entry gives the file's
rows and, for each row, what comes of it with the mode and without it. The table is run
for a dry run and a commit, as JSON and as CSV, and each run asserts the whole answer,
byte for byte, and every row of every table afterwards. The answers without the mode are
the ones the import gave before it had one.
"""

import csv
import io
import json
from datetime import datetime
from unittest.mock import patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.services import bulk_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import add_device, add_driver, add_template

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-0000000000aa", "username": "importer", "role": "admin"}
COLUMNS = bulk_service.DEVICE_CSV_COLUMNS
# Long before any write of a test: SQLite's clock has whole seconds, so an update right
# after the create would otherwise leave `updated_at` as it was.
SEEDED_AT = datetime(2020, 1, 1)
# Every value differs from every seeded device's.
ROW = {
    "template_name": "Base",
    "topology_type": "CLOUD",
    "status": "MAINTENANCE",
    "field_data": {"k": "from the file"},
    "poll_interval_seconds": 999,
}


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
    blanks (all on template `Base`), a template `Other`, and the default group."""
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
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            driver = await add_driver(ac, "Drv")
            base = await add_template(ac, "Base", driver)
            await add_template(ac, "Other", driver)
            for n, name in enumerate(("X", "Y ", "  ")):
                await add_device(ac, name, base["id"], n)
            async with SessionLocal() as db:
                await db.execute(update(Device).values(updated_at=SEEDED_AT))
                await db.commit()
            yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _file(items: list[dict], fmt: str) -> bytes:
    if fmt == "json":
        return json.dumps(items).encode()
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS)
    writer.writeheader()
    for item in items:
        writer.writerow({k: json.dumps(v) if isinstance(v, dict) else v for k, v in item.items()})
    return out.getvalue().encode()


async def _post(client, body: bytes, fmt: str, dry_run: bool = False, **params):
    return await client.post(
        "/devices/import",
        params={"format": fmt, "dry_run": str(dry_run).lower(), **params},
        files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
    )


def _taken(name: str) -> str:
    return f"Device with name '{name}' already exists"


def _differs(written: str, stored: str, advice: str) -> str:
    return (
        f"no device is named {written!r}, but one is named {stored!r}, and the names differ "
        f"only by a space at the start or end; {advice}"
    )


def _differs_today(written: str, stored: str) -> str:
    advice = f"correct the name to update {stored!r}, or give a new device another name"
    return _differs(written, stored, advice)


def _differs_create_only(written: str, stored: str) -> str:
    return _differs(written, stored, "give a new device another name")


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

# The row's name, what it changes of ROW, its outcome without the mode, and its outcome
# with it (None: the same). An outcome is `create`, `update`, or a reject reason.
CASES = {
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
        ("X\0", {"template_name": "Nope"}, NUL_NAME, None),
    ],
    "no row": [],
}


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
@pytest.mark.parametrize("rows", CASES.values(), ids=CASES)
async def test_each_kind_of_row_has_its_exact_answer_and_leaves_exactly_its_writes(
    client, rows, mode, fmt, dry_run
):
    before = await _tables()
    outcomes = [
        (name, only if mode == "true" and only is not None else today)
        for name, _, today, only in rows
    ]
    items = [{"name": name, **ROW, **changes} for name, changes, _, _ in rows]

    params = {} if mode is None else {"create_only": mode}
    resp = await _post(client, _file(items, fmt), fmt, dry_run, **params)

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
    changed = {"devices", "device_group_devices"}
    assert {t: r for t, r in after.items() if t not in changed} == {
        t: r for t, r in before.items() if t not in changed
    }
    old = {row["name"]: row for row in before["devices"]}
    new = {row["name"]: row for row in after["devices"]}
    assert set(new) == set(old) | created
    for name in set(old) - updated:
        assert new[name] == old[name]
    assert all(new[name]["field_data"] == ROW["field_data"] for name in created | updated)
    # A new device joins the default group; nothing else joins or leaves one.
    joined = [
        row for row in after["device_group_devices"] if row not in before["device_group_devices"]
    ]
    assert {row["device_id"] for row in joined} == {new[name]["id"] for name in created}
    assert len(after["device_group_devices"]) == len(before["device_group_devices"]) + len(created)


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_create_only_dry_run_reports_what_the_commit_then_does(client, fmt):
    """Row for row on the same data (INV-BULK-18), over every kind of row in one file."""
    items = [{"name": n, **ROW, **changes} for rows in CASES.values() for n, changes, _, _ in rows]
    body = _file(items, fmt)
    rehearsed = (await _post(client, body, fmt, dry_run=True, create_only="true")).json()
    committed = (await _post(client, body, fmt, create_only="true")).json()
    assert rehearsed.pop("dry_run") is True
    assert committed.pop("dry_run") is False
    assert rehearsed == committed
    assert committed["created"] > 0 and committed["rejected"] > 0
    assert committed["updated"] == 0


SHAPE = "JSON import must be a list of records or an object with an 'items' list"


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
    client, body, fmt, status, answer, mode
):
    before = await _tables()
    resp = await _post(client, body, fmt, **({} if mode is None else {"create_only": mode}))
    assert resp.status_code == status, resp.text
    if answer is None:
        answer = {"detail": "Import file must be UTF-8 encoded; re-save it as UTF-8 and retry"}
    assert resp.json() == answer
    assert await _tables() == before


async def test_items_that_are_not_rows_keep_their_reasons_in_the_mode(client):
    body = json.dumps([1, None, {"name": 5}, {"name": None}, {"name": "X", **ROW}]).encode()
    resp = await _post(client, body, "json", create_only="true")
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "row is not an object"),
        ("reject", "row is not an object"),
        ("reject", "name: must be a string"),
        ("reject", NO_NAME),
        ("reject", _taken("X")),
    ]


@pytest.mark.parametrize("value", ["maybe", "", "2", "null"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_value_that_is_no_boolean_is_a_422_that_names_the_parameter(client, value, dry_run):
    before = await _tables()
    body = _file([{"name": "N", **ROW}, {"name": "X", **ROW}], "json")
    resp = await _post(client, body, "json", dry_run, create_only=value)
    assert resp.status_code == 422, resp.text
    assert [error["loc"] for error in resp.json()["detail"]] == [["query", "create_only"]]
    assert await _tables() == before


@pytest.mark.parametrize(
    "values, outcome",
    [
        (["false", "true"], _taken("X")),
        (["true", "true"], _taken("X")),
        (["true", "false"], None),
    ],
)
async def test_of_two_values_the_last_one_counts(client, values, outcome):
    """As for `dry_run` and `format`: the framework reads a parameter's last value."""
    resp = await _post(client, _file([{"name": "X", **ROW}], "json"), "json", create_only=values)
    assert resp.status_code == 200, resp.text
    action = "update" if outcome is None else "reject"
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [(action, outcome)]


@pytest.mark.parametrize(
    "sent",
    [
        {"params": {"Create_Only": "true"}},
        {"params": {"createOnly": "true"}},
        {"data": {"create_only": "true"}},
    ],
    ids=["another-case", "camel-case", "form-field"],
)
async def test_the_mode_is_read_from_the_query_under_its_exact_name_only(client, sent):
    """Sent any other way it is ignored, and the import updates (docs/BULK_IMPORT_EXPORT.md)."""
    file = {"file": ("d.json", io.BytesIO(_file([{"name": "X", **ROW}], "json")), "text/plain")}
    resp = await client.post("/devices/import", files=file, **sent)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [("update", None)]


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_the_parameter_on_the_export_changes_nothing(client, fmt):
    plain = await client.get("/devices/export", params={"format": fmt})
    marked = await client.get("/devices/export", params={"format": fmt, "create_only": "true"})
    assert marked.status_code == plain.status_code == 200
    assert marked.content == plain.content
    assert marked.headers["X-Export-Skipped"] == plain.headers["X-Export-Skipped"]


async def test_the_mode_asks_the_database_no_more_than_an_import_without_it(client):
    """Counted in SELECTs on `devices`, one file of new names each way."""
    counts = []
    for n, mode in enumerate(("false", "true")):
        selects = []

        def note(conn, cursor, statement, *_, selects=selects):
            if statement.startswith("SELECT") and "FROM devices" in statement:
                selects.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", note)
        try:
            items = [{"name": f"N{n}{i}", **ROW} for i in range(5)]
            resp = await _post(client, _file(items, "json"), "json", create_only=mode)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", note)
        assert resp.json()["created"] == 5
        counts.append(len(selects))
    assert counts[1] == counts[0] > 0


@pytest.mark.parametrize("name", ["X", "Y "])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_device_that_takes_the_name_after_the_judgment_is_never_updated(
    client, monkeypatch, dry_run, name
):
    """The judgment says the name is free and a device has it when the row is written:
    the insert refuses it with the same reason, and the device keeps every value."""

    async def judged_free(db, _name):
        return None

    monkeypatch.setattr(bulk_service, "_create_only_refusal", judged_free)
    before = await _tables()
    items = [{"name": name, **ROW}, {"name": "N", **ROW}]
    resp = await _post(client, _file(items, "json"), "json", dry_run, create_only="true")
    assert resp.status_code == 200, resp.text
    assert resp.content == _answer([(name, _taken(name)), ("N", "create")], dry_run)
    after = await _tables()
    assert [row for row in after["devices"] if row["name"] != "N"] == before["devices"]
    async with SessionLocal() as db:
        members = (await db.execute(select(DeviceGroupDevice.device_id))).scalars().all()
    assert len(members) == len(set(members)) == (3 if dry_run else 4)
