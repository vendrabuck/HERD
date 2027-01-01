"""The rehearsal of templates and the devices that use them (issue #2610, INV-BULK-32),
through the real route.

`test_a_device_row_follows_the_end_of_its_templates_row` is the table of the one judgment
the rehearsal adds, and the generated documents (`_rehearsal_sets.py`) hold every row of
the rehearsal to what the two real imports then report. After each the whole database is
compared with what it held before.
"""

import io
import json
import logging
import random
import threading
from collections import Counter
from unittest.mock import Mock

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.routers import bulk as bulk_router
from app.schemas.bulk import BulkImportReport, RowResult
from app.services import bulk_service
from herd_common.column_text import NUL_TEXT_MESSAGE
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._rehearsal_sets import (
    SECTIONS,
    compared,
    generated,
    imported,
    rehearsed,
    seeded,
    tables,
)

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-0000000000aa", "username": "importer", "role": "admin"}
SHAPE = "Rehearsal must be an object with a 'templates' list and a 'devices' list"
PATH = "/import/rehearsal"


async def _get_db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await seeded(SessionLocal)
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _template(name, **more) -> dict:
    row = {"name": name, "driver_name": "Drv", "vendor": "V", "model": "M", "sections": SECTIONS}
    return {**row, **more}


def _device(name, template_name, **more) -> dict:
    row = {"name": name, "template_name": template_name, "topology_type": "PHYSICAL"}
    return {**row, "field_data": {"ip": "192.0.2.1"}, **more}


def _outcomes(report: dict) -> list[tuple]:
    return [(r["identity"], r["action"], r["reason"]) for r in report["rows"]]


def _refused(name: str) -> str:
    return f"its template {name!r} was refused in the same file"


def _unknown(name: str) -> str:
    return f"template not found by name: {name!r}"


BAD = {"driver_name": "Nope"}
# The document's template rows, the template a device row names, and the row's reason,
# None where it creates the device. `Stored`, `Twin`, and `Twin ` are stored.
ENDS = {
    "created": ([_template("New")], "New", None),
    "created, read without its spaces": ([_template("New")], " New ", None),
    "created under a name with a space": ([_template("New ")], "New ", None),
    "rejected": ([_template("New", **BAD)], "New", _refused("New")),
    "rejected, and stored": ([_template("Stored")], "Stored", _refused("Stored")),
    "rejected, and stored, read without its spaces": (
        [_template("Stored")],
        " Stored",
        _refused("Stored"),
    ),
    "rejected for a space that keeps it from a stored one": (
        [_template(" Stored")],
        " Stored",
        _refused(" Stored"),
    ),
    "that one rejected, the stored one named": ([_template(" Stored")], "Stored", None),
    "one of two that a space keeps apart": ([_template("Twin")], "Twin", _refused("Twin")),
    "the other of the two": ([_template("Twin")], "Twin ", None),
    "neither of the two, the one with the space rejected": ([_template("Twin ")], "Twin  ", None),
    "rejected in another case": ([_template("stored", **BAD)], "Stored", None),
    "in another case than the rejected one": (
        [_template("New", **BAD)],
        "new",
        _unknown("new"),
    ),
    "created, then repeated": ([_template("New"), _template("New")], "New", None),
    "rejected, then created": ([_template("New", **BAD), _template("New")], "New", None),
    "rejected twice": ([_template("New", **BAD)] * 2, "New", _refused("New")),
    "rejected beside one that is created": (
        [_template("New", **BAD), _template("Other")],
        "New",
        _refused("New"),
    ),
    "not in the document, but stored": ([_template("New", **BAD)], "Stored", None),
    "not in the document and not stored": ([_template("New")], "Nope", _unknown("Nope")),
    "rejected without a name": ([_template(None), 7], "None", _unknown("None")),
    "a name of nothing but spaces": (
        [_template("  ")],
        "  ",
        "missing required field: template_name",
    ),
    "a name that is no string": ([_template(5)], 5, "template_name: must be a string"),
}


@pytest.mark.parametrize(("templates", "named", "reason"), ENDS.values(), ids=ENDS)
async def test_a_device_row_follows_the_end_of_its_templates_row(client, templates, named, reason):
    before = await tables(SessionLocal)
    joint = await rehearsed(client, templates, [_device("dev", named)])
    action = "create" if reason is None else "reject"
    assert _outcomes(joint["devices"]) == [("dev", action, reason)]
    assert await tables(SessionLocal) == before


async def test_the_answer_is_two_import_reports(client):
    joint = await rehearsed(
        client,
        [_template("New"), _template("Stored")],
        [_device("a", "New"), _device("b", "Stored"), _device("c", "New", field_data={})],
    )

    def row(n, action, identity, reason=None):
        return {"row": n, "action": action, "identity": identity, "reason": reason}

    counts = {"dry_run": True, "updated": 0, "skipped": 0}
    assert joint == {
        "templates": {
            **counts,
            **{"total": 2, "created": 1, "rejected": 1},
            "rows": [
                row(0, "create", "New"),
                row(1, "reject", "Stored", "Template with name 'Stored' already exists"),
            ],
        },
        "devices": {
            **counts,
            **{"total": 3, "created": 1, "rejected": 2},
            "rows": [
                row(0, "create", "a"),
                row(1, "reject", "b", _refused("Stored")),
                row(2, "reject", "c", "Required field missing: ip"),
            ],
        },
    }


async def test_a_device_row_is_judged_by_its_name_before_its_template(client):
    """INV-BULK-31's order holds: the template is read after the row's own name."""
    devices = [
        _device("held", "Stored"),
        _device(" held", "Stored"),
        _device(None, "Stored"),
        _device("nul\x00", "Stored"),
        _device("free", "Stored", topology_type="MOON", field_data="{oops"),
    ]
    joint = await rehearsed(client, [_template("Stored")], devices)
    assert _outcomes(joint["devices"]) == [
        ("held", "reject", "Device with name 'held' already exists"),
        (
            " held",
            "reject",
            "no device is named ' held', but one is named 'held', and the names differ only "
            "by a space at the start or end; give a new device another name",
        ),
        (None, "reject", "missing required field: name"),
        ("nul\x00", "reject", f"name: {NUL_TEXT_MESSAGE}"),
        ("free", "reject", _refused("Stored")),
    ]


async def test_a_row_refused_for_its_template_leaves_its_name_free(client):
    devices = [_device("dev", "Stored"), _device("dev", "New"), _device("dev", "New")]
    joint = await rehearsed(client, [_template("Stored"), _template("New")], devices)
    assert _outcomes(joint["devices"]) == [
        ("dev", "reject", _refused("Stored")),
        ("dev", "create", None),
        ("dev", "reject", "Device with name 'dev' already exists"),
    ]


async def test_the_imports_give_the_name_to_the_row_the_rehearsal_refused(client):
    """The other half of the one difference: the device import creates the refused row on
    the stored template, so the row that reads `create` in the rehearsal finds its name
    taken. The generated comparison does not show this: it sends the refused rows under a
    template nobody has."""
    templates = [_template("Stored"), _template("New")]
    devices = [_device("dev", "Stored"), _device("dev", "New"), _device(" dev", "New")]
    joint = await rehearsed(client, templates, devices)
    assert [row["action"] for row in joint["devices"]["rows"]] == ["reject", "create", "reject"]
    await imported(client, "templates", templates)
    second = await imported(client, "devices", devices)
    assert [row["action"] for row in second["rows"]] == ["create", "reject", "reject"]
    assert second["rows"][1]["reason"] == "Device with name 'dev' already exists"


@pytest.mark.parametrize("dry_run", ["true", "false"])
async def test_the_device_import_still_takes_the_stored_template(client, dry_run):
    """Only the rehearsal knows of rejected templates. The same rows sent to the two
    imports create the device on the stored template of the name."""
    first = await imported(client, "templates", [_template("Stored")], dry_run=dry_run)
    assert first["rejected"] == 1
    second = await imported(client, "devices", [_device("dev", "Stored")], dry_run=dry_run)
    assert _outcomes(second) == [("dev", "create", None)]


async def test_a_rehearsal_says_of_each_row_what_the_two_imports_say(client):
    """Generated documents. Every kind of end a row can have came up."""
    seen = Counter()
    for seed in range(120):
        await seeded(SessionLocal)
        seen += await compared(client, SessionLocal, *generated(random.Random(seed)))
    assert (
        min(
            seen[kind]
            for kind in (
                "templates create",
                "templates reject",
                "devices create",
                "devices reject",
                "devices created on a template of the document",
                "refused with its template",
                "refused with its template, which is stored",
            )
        )
        >= 25
    ), seen
    assert not {kind for kind in seen if kind.endswith(("update", "skip"))}


# Nothing is written ------------------------------------------------------------------

_DOCUMENT = {
    "templates": [_template("New"), _template("Stored")],
    "devices": [_device("a", "New"), _device("b", "Stored"), _device("c", "Twin")],
}


def _file(raw) -> dict:
    raw = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
    return {"file": ("f.json", io.BytesIO(raw), "application/json")}


@pytest.mark.parametrize(
    "sent",
    [
        {"dry_run": "false"},
        {"dry_run": "0", "create_only": "false", "format": "csv"},
        {"commit": "true", "write": "1", "confirm": "yes", "apply": "true"},
    ],
    ids=lambda sent: " ".join(sent),
)
@pytest.mark.parametrize("where", ["params", "data", "document"])
async def test_nothing_a_caller_can_send_makes_it_write(client, where, sent):
    before = await tables(SessionLocal)
    plain = await client.post(PATH, files=_file(_DOCUMENT))
    if where == "document":
        resp = await client.post(PATH, files=_file({**sent, **_DOCUMENT}))
    else:
        resp = await client.post(PATH, files=_file(_DOCUMENT), **{where: sent})
    assert resp.status_code == plain.status_code == 200
    assert resp.content == plain.content
    assert await tables(SessionLocal) == before


def test_the_route_declares_its_file_and_nothing_else():
    described = app.openapi()
    operation = described["paths"][PATH]["post"]
    assert "parameters" not in operation
    body = operation["requestBody"]["content"]
    assert list(body) == ["multipart/form-data"]
    name = body["multipart/form-data"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert list(described["components"]["schemas"][name]["properties"]) == ["file"]


@pytest.mark.parametrize("step", ["_refused_names", "_import_device_rows", "BulkRehearsalReport"])
async def test_a_request_that_fails_half_way_leaves_nothing(client, monkeypatch, step):
    """A failure outside any one row: after the templates, and after the devices."""
    before = await tables(SessionLocal)
    monkeypatch.setattr(bulk_service, step, Mock(side_effect=RuntimeError("half way")))
    resp = await client.post(PATH, files=_file(_DOCUMENT))
    assert resp.status_code == 500
    assert await tables(SessionLocal) == before


# The document --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document",
    [
        [],
        [_template("New")],
        None,
        7,
        "templates",
        {},
        {"templates": []},
        {"devices": []},
        {"items": []},
        {"templates": [], "devices": None},
        {"templates": {}, "devices": []},
        {"templates": [], "devices": {"items": []}},
        {"templates": "[]", "devices": []},
        {"Templates": [], "devices": []},
    ],
    ids=repr,
)
async def test_a_document_of_another_shape_is_refused(client, document):
    resp = await client.post(PATH, files=_file(document))
    assert (resp.status_code, resp.json()) == (422, {"detail": SHAPE})


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{oops",
        b"\xff\xfe",
        b'{"templates": [{"name": "\\ud800"}], "devices": []}',
        b'{"templates": [], "devices": [{"name": "\\ud800"}]}',
        b"[" * 100_000,
        b'{"templates": [' + b"1" * 5000 + b'], "devices": []}',
    ],
    ids=["empty", "no JSON", "no UTF-8", "surrogate", "in devices", "too deep", "too long"],
)
async def test_a_file_the_imports_cannot_read_is_refused_with_their_words(client, raw):
    refused = await client.post(PATH, files=_file(raw))
    by_the_import = await client.post("/templates/import", files=_file(raw))
    assert refused.status_code == by_the_import.status_code == 422
    assert refused.content == by_the_import.content


async def test_an_empty_document_and_a_byte_order_mark_are_read(client):
    raw = b"\xef\xbb\xbf" + json.dumps({"version": 1, "templates": [], "devices": []}).encode()
    resp = await client.post(PATH, files=_file(raw))
    assert resp.status_code == 200
    assert [resp.json()[part]["total"] for part in ("templates", "devices")] == [0, 0]


async def test_a_file_one_byte_over_the_bound_is_refused(client, monkeypatch):
    raw = json.dumps(_DOCUMENT).encode()
    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(raw))
    assert (await client.post(PATH, files=_file(raw))).status_code == 200
    over = await client.post(PATH, files=_file(raw + b" "))
    assert over.status_code == 413
    assert str(len(raw)) in over.json()["detail"][0]["msg"]


async def test_a_user_who_is_no_admin_is_refused(client):
    app.dependency_overrides[get_current_user_payload] = lambda: {**ADMIN, "role": "user"}
    resp = await client.post(PATH, files=_file(b"{oops"))
    assert resp.status_code == 403


async def test_the_document_and_its_cells_are_read_off_the_loop(client, monkeypatch):
    """Every decode of the file and of a JSON text cell runs on a worker thread."""
    here, threads, loads = threading.get_ident(), [], json.loads

    def recorded(*args, **kwargs):
        threads.append(threading.get_ident())
        return loads(*args, **kwargs)

    document = {
        "templates": [_template("New", sections=json.dumps(SECTIONS))],
        "devices": [_device("dev", "New", field_data='{"ip": "192.0.2.1"}')],
    }
    with monkeypatch.context() as patched:
        patched.setattr(bulk_service.json, "loads", recorded)
        resp = await client.post(PATH, files=_file(document))
    assert [resp.json()[part]["created"] for part in ("templates", "devices")] == [1, 1]
    assert len(threads) == 3 and here not in threads


async def test_no_connection_is_held_while_the_document_is_read(client, monkeypatch):
    """The read can wait for a bulk slot without a bound, so it comes before the first
    use of the database."""
    order = []
    read, session = bulk_service.run_bulk_work, bulk_service.rehearsal_session

    async def reading(*args):
        order.append("read")
        return await read(*args)

    def rehearsing(db, turn):
        order.append("rehearsal")
        assert not db.in_transaction()
        return session(db, turn)

    monkeypatch.setattr(bulk_service, "run_bulk_work", reading)
    monkeypatch.setattr(bulk_service, "rehearsal_session", rehearsing)
    await rehearsed(client, [_template("New")], [_device("dev", "New")])
    assert order == ["read", "rehearsal"]


async def test_no_log_line_holds_a_value_of_the_document(client, caplog):
    """Field data can hold credentials, in a row that creates and in one that does not."""
    caplog.set_level(logging.DEBUG)
    value = "s3cr3t-of-a-row"
    joint = await rehearsed(
        client,
        [_template("New"), _template("Bad", vendor="V" * 256, description=value)],
        [
            _device("a", "New", field_data={"ip": value}),
            _device("b", "New", field_data={"ip": value, "slots": value}),
            _device("c", "New", field_data=f'{{"ip": "{value}'),
            _device("d", "Bad", field_data={"ip": value}),
        ],
    )
    actions = [row["action"] for part in joint.values() for row in part["rows"]]
    assert actions == ["create", "reject", "create", "reject", "reject", "reject"]
    assert value not in json.dumps(joint)
    service = [record for record in caplog.records if record.name.startswith(("app", "herd"))]
    assert not [record for record in service if value in f"{record.getMessage()} {vars(record)}"]


# What it costs --------------------------------------------------------------------------


async def test_it_asks_the_database_what_the_two_dry_runs_ask(client):
    """One template and 50 devices on it. The device import alone cannot resolve the
    template, so its dry run is made once the template is stored."""
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        if not statement.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN")):
            statements.append(statement)

    templates = [_template("New")]
    devices = [_device(f"d{n}", "New") for n in range(50)]
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await rehearsed(client, templates, devices)
        joint = statements.copy()
        statements.clear()
        await imported(client, "templates", templates, dry_run="true")
        apart = statements.copy()
        await imported(client, "templates", templates)
        statements.clear()
        await imported(client, "devices", devices, dry_run="true")
        apart += statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert joint == apart


# The names a report refused ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("rows", "names"),
    [
        ([], set()),
        ([("create", "a")], set()),
        ([("reject", "a")], {"a"}),
        ([("create", "a"), ("reject", "a")], set()),
        ([("reject", "a"), ("create", "a")], set()),
        ([("reject", None), ("reject", " ")], {" "}),
        ([("create", "a"), ("reject", "a "), ("reject", "A")], {"a ", "A"}),
    ],
)
def test_the_refused_names_are_those_no_row_created(rows, names):
    report = BulkImportReport(
        **dict.fromkeys(("total", "created", "updated", "skipped", "rejected"), 0),
        dry_run=True,
        rows=[RowResult(row=n, action=a, identity=i) for n, (a, i) in enumerate(rows)],
    )
    assert bulk_service._refused_names(report) == names
