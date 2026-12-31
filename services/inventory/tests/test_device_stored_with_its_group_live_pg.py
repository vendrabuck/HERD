"""Postgres-live proof that a device and its "No Pool" membership are stored together or
not at all, whoever creates the device (issue #2599, INV-DEV-4, INV-BULK-7, INV-DYN-6).

SQLite cannot show it: there one writer at a time holds the whole database, so no other
request can delete the group while a create is under way, and no statement times out, is
picked as a deadlock's victim, or loses its server process.

Every creator (`CREATORS`: `POST /devices`, an import row, a create-only import row, and
the internal dynamic instance create) runs through its real route, each request's session
on its own connection, against three tables:

- a fault: the membership's insert is refused with an SQLSTATE, canceled by a statement
  timeout, or loses its connection, and the commit itself is refused. The answer is a
  failure (a 500, the worded refusal of a deadlock, or a `reject` with its fixed
  reason), no device, membership, port, or outbox row is stored, a dry run reports and
  leaves the same, and the same request made again without the fault stores the device in
  its group. The opposite fault, a read-back
  that fails once the commit is done, is answered as the success it is;
- a second request: the group deleted, renamed, or deleted and made again before the
  membership's statement, while that statement waits, and between it and the commit; the
  same name created twice at the same moment; a file of names beside single creates of
  the same names; and a create that fails while another waits for its name;
- a request cut off: its task canceled at each step between the device's insert and the
  end of the create.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test runs in a scratch schema of its own (issue #2245), so
the group it deletes and the trigger it adds are never the running stack's, and a whole
table's content is the test's own but for the foreign device `ledger` seeds, which must be
unchanged after it.
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.outbox import OutboxEvent
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import inventory_service
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a005", "role": "admin", "username": "pg"}
UNAVAILABLE = "the database was unavailable or busy; run the import again"
# The body of the answer to a request PostgreSQL refused to end a deadlock (INV-ERR-1).
DEADLOCK = (
    '{"detail":"Another request held what this one needed; nothing was stored. Send it again"}'
)
STATEMENT_TIMEOUT_MS = 400

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

CREATORS = ["device create", "import row", "create-only import row", "dynamic instance create"]
IMPORTS = ["import row", "create-only import row"]

_REAL_ADD = inventory_service.add_device_to_no_pool
_REAL_READ_BACK = inventory_service.read_committed


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "device_with_group") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = create_async_engine(
        PG_DSN,
        pool_size=20,
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    await assert_connected_schema(engine, schema)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def pg_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _add(sessions, *rows):
    async with sessions() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()
    return rows


async def _run(sessions, *statements) -> None:
    async with sessions() as s:
        for statement in statements:
            await s.execute(statement)
        await s.commit()


def _driver(connection_type: str) -> DriverPackage:
    key = uuid.uuid4().hex[:8]
    return DriverPackage(
        name=f"drv-{key}",
        connection_type=connection_type,
        filename="d.zip",
        storage_key=f"{key}/d.zip",
        size_bytes=1,
        sha256="0" * 64,
        uploaded_by="pg",
    )


@pytest.fixture
async def lab(sessions):
    """The "No Pool" group, one template for each kind of create, and a foreign device in
    its own group, which must be unchanged after the test."""
    (pool, other) = await _add(
        sessions, DeviceGroup(name="No Pool"), DeviceGroup(name="Another group")
    )
    (driver, hv_driver, hypervisor) = await _add(
        sessions,
        _driver("Management"),
        _driver("Hypervisor"),
        Hypervisor(
            name="hv",
            endpoint="https://hv.example",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
        ),
    )
    common = {"vendor": "V", "model": "M", "sections": []}
    (device_template, dynamic_template) = await _add(
        sessions,
        DeviceTemplate(name="tpl", template_type="device", driver_id=driver.id, **common),
        DeviceTemplate(
            name="dyn",
            template_type="dynamic",
            driver_id=hv_driver.id,
            hypervisor_id=hypervisor.id,
            **common,
        ),
    )
    (foreign,) = await _add(
        sessions,
        Device(
            name="foreign",
            template_id=device_template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={},
        ),
    )
    await _add(sessions, DeviceGroupDevice(device_group_id=other.id, device_id=foreign.id))
    yield {"device": device_template.id, "dynamic": dynamic_template.id, "pool": pool.id}
    assert (await _stored(sessions, everything=True))["foreign"] == ["Another group"]


async def _stored(sessions, everything: bool = False) -> dict[str, list[str]]:
    """Each stored device's name with the names of its groups; the foreign device is left
    out unless `everything`."""
    async with sessions() as s:
        rows = await s.execute(
            select(Device.name, DeviceGroup.name)
            .outerjoin(DeviceGroupDevice, DeviceGroupDevice.device_id == Device.id)
            .outerjoin(DeviceGroup, DeviceGroup.id == DeviceGroupDevice.device_group_id)
        )
        stored: dict[str, list[str]] = {}
        for device, group in rows.all():
            stored.setdefault(device, []).extend([group] if group else [])
    if not everything:
        stored.pop("foreign", None)
    return stored


async def _assert_nothing_stored(sessions) -> None:
    assert await _stored(sessions) == {}
    async with sessions() as s:
        memberships = await s.scalar(select(func.count()).select_from(DeviceGroupDevice))
        ports = await s.scalar(select(func.count()).select_from(Port))
        events = await s.scalar(select(func.count()).select_from(OutboxEvent))
    # The one membership is the foreign device's.
    assert (memberships, ports, events) == (1, 0, 0)


async def _import(client, names, create_only: bool, dry_run: bool = False):
    rows = [{"name": n, "template_name": "tpl", "topology_type": "PHYSICAL"} for n in names]
    params = {"format": "json", "dry_run": str(dry_run).lower()}
    if create_only:
        params["create_only"] = "true"
    return await client.post(
        "/devices/import",
        params=params,
        files={"file": ("f.json", io.BytesIO(json.dumps(rows).encode()))},
    )


async def _create(client, lab, creator: str, name: str = "new", dry_run: bool = False):
    """One create of the device `name` through `creator`'s route: ("created", None) or
    ("failed", what the answer says)."""
    if creator in IMPORTS:
        resp = await _import(client, [name], creator == "create-only import row", dry_run)
        assert resp.status_code == 200, resp.text
        (row,) = resp.json()["rows"]
        assert row["identity"] == name
        if row["action"] == "create":
            return "created", None
        return "failed", (row["action"], row["reason"])
    if creator == "device create":
        body = {"name": name, "template_id": str(lab["device"]), "topology_type": "PHYSICAL"}
        resp = await client.post("/devices", json=body)
    else:
        body = {
            "name": name,
            "template_id": str(lab["dynamic"]),
            "reservation_id": str(uuid.uuid4()),
        }
        resp = await client.post(
            "/devices/internal", json=body, headers={"X-Internal-Token": "test-token"}
        )
    if resp.status_code == 201:
        assert resp.json()["name"] == name
        return "created", None
    return "failed", (resp.status_code, resp.text)


# ---- a fault ----


def _staged(body: str, table: str, when: str = "TRIGGER staged BEFORE INSERT") -> list:
    """The statements that make every insert into `table` run `body`, a trigger's."""
    function = f"CREATE FUNCTION staged() RETURNS trigger LANGUAGE plpgsql AS $$ {body} $$"
    each = f"CREATE {when} ON {table} FOR EACH ROW EXECUTE FUNCTION staged()"
    return [text(function), text(each)]


def _raises(sqlstate: str) -> str:
    return f"BEGIN RAISE EXCEPTION 'staged' USING ERRCODE = '{sqlstate}'; END"


# What the membership's insert meets, and the reason an import row then has.
FAULTS = {
    "serialization failure": (_raises("40001"), UNAVAILABLE),
    "deadlock victim": (_raises("40P01"), UNAVAILABLE),
    "canceled statement": (_raises("57014"), UNAVAILABLE),
    "statement timeout": ("BEGIN PERFORM pg_sleep(30); RETURN NEW; END", UNAVAILABLE),
    "lost connection": (
        "BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(30); "
        "RETURN NEW; END",
        UNAVAILABLE,
    ),
    "a refusal of its own": (
        _raises("23514"),
        "the database refused the row: a value is outside what the database allows",
    ),
}


@pytest.fixture
async def impatient_client(schema, client):
    """The client with a short statement timeout on every request's connection."""
    engine = create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "statement_timeout": str(STATEMENT_TIMEOUT_MS),
            }
        },
    )

    async def impatient_db():
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[get_db] = impatient_db
    yield client
    await engine.dispose()


def _failure(creator: str, fault: str, reason: str):
    if creator in IMPORTS:
        return "failed", ("reject", reason)
    if fault == "deadlock victim":
        # INV-ERR-1: 503 for the internal create, which execution then makes again.
        return "failed", (409 if creator == "device create" else 503, DEADLOCK)
    return "failed", (500, "Internal Server Error")


@pytest.mark.parametrize("creator", CREATORS)
@pytest.mark.parametrize("fault", FAULTS)
async def test_a_membership_that_cannot_be_written_leaves_no_device(
    impatient_client, sessions, lab, fault, creator
):
    """The create fails, nothing of it is stored, and the same request made again without
    the fault creates the device in its group. A dry run says and leaves the same."""
    body, reason = FAULTS[fault]
    await _run(sessions, *_staged(body, "device_group_devices"))

    if creator in IMPORTS:
        rehearsed = await _create(impatient_client, lab, creator, dry_run=True)
        assert rehearsed == _failure(creator, fault, reason)
        await _assert_nothing_stored(sessions)
    assert await _create(impatient_client, lab, creator) == _failure(creator, fault, reason)
    await _assert_nothing_stored(sessions)

    await _run(sessions, text("DROP FUNCTION staged() CASCADE"))
    assert await _create(impatient_client, lab, creator) == ("created", None)
    assert await _stored(sessions) == {"new": ["No Pool"]}


async def test_an_instance_create_sent_again_under_its_request_id_joins_the_group(
    client, sessions, lab
):
    """As the execution service sends it: a `request_id` and no name. The membership is
    refused, and the same request sent again stores one device, in its group."""
    body = {
        "template_id": str(lab["dynamic"]),
        "reservation_id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
    }

    async def send():
        return await client.post(
            "/devices/internal", json=body, headers={"X-Internal-Token": "test-token"}
        )

    await _run(sessions, *_staged(_raises("40001"), "device_group_devices"))
    assert (await send()).status_code == 500
    await _assert_nothing_stored(sessions)

    await _run(sessions, text("DROP FUNCTION staged() CASCADE"))
    made, again = await send(), await send()
    assert (made.status_code, again.status_code) == (201, 201)
    assert made.json() == again.json()
    assert await _stored(sessions) == {made.json()["name"]: ["No Pool"]}


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_commit_that_is_refused_leaves_no_device(client, sessions, lab, creator):
    """The refusal comes at the COMMIT, from a deferred constraint trigger, once every
    statement of the create has passed."""
    when = "CONSTRAINT TRIGGER staged AFTER INSERT"
    table = "device_group_devices DEFERRABLE INITIALLY DEFERRED"
    await _run(sessions, *_staged(_raises("40001"), table, when))

    assert await _create(client, lab, creator) == _failure(creator, "a refused commit", UNAVAILABLE)
    await _assert_nothing_stored(sessions)


@pytest.mark.parametrize("creator", IMPORTS)
async def test_a_row_whose_membership_is_refused_leaves_the_rows_around_it(
    client, sessions, lab, creator
):
    """Only the refused row's device is missing: the rows before and after it are stored,
    each in its group, and the dry run's rows read the same."""
    body = (
        "BEGIN IF EXISTS (SELECT 1 FROM devices WHERE id = NEW.device_id AND name = 'b') THEN "
        "RAISE EXCEPTION 'staged' USING ERRCODE = '40001'; END IF; RETURN NEW; END"
    )
    await _run(sessions, *_staged(body, "device_group_devices"))
    only = creator == "create-only import row"

    rehearsed = (await _import(client, ["a", "b", "c"], only, dry_run=True)).json()
    await _assert_nothing_stored(sessions)
    committed = (await _import(client, ["a", "b", "c"], only)).json()

    assert committed["rows"] == rehearsed["rows"]
    assert [(r["action"], r["reason"]) for r in committed["rows"]] == [
        ("create", None),
        ("reject", UNAVAILABLE),
        ("create", None),
    ]
    assert await _stored(sessions) == {"a": ["No Pool"], "c": ["No Pool"]}


@pytest.mark.parametrize("creator", IMPORTS)
async def test_a_connection_lost_in_a_file_ends_a_dry_run_and_not_an_import(
    client, sessions, lab, creator
):
    """The second row's membership loses the connection. The import rejects that row and goes
    on with a new connection; a dry run is one transaction on the lost one, so it rejects
    every row after it too, and stores nothing."""
    body = (
        "BEGIN IF EXISTS (SELECT 1 FROM devices WHERE id = NEW.device_id AND name = 'b') THEN "
        "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(30); END IF; "
        "RETURN NEW; END"
    )
    await _run(sessions, *_staged(body, "device_group_devices"))
    only = creator == "create-only import row"

    rehearsed = (await _import(client, ["a", "b", "c", "d"], only, dry_run=True)).json()
    await _assert_nothing_stored(sessions)
    committed = (await _import(client, ["a", "b", "c", "d"], only)).json()

    created, rejected = ("create", None), ("reject", UNAVAILABLE)
    outcomes = [
        [(r["action"], r["reason"]) for r in report["rows"]] for report in (rehearsed, committed)
    ]
    assert outcomes[0] == [created, rejected, rejected, rejected]
    assert outcomes[1] == [created, rejected, created, created]
    assert await _stored(sessions) == {n: ["No Pool"] for n in ("a", "c", "d")}


READ_BACK_FAULTS = {
    "a failed statement": "SELECT 1 / 0",
    "a lost connection": "SELECT pg_terminate_backend(pg_backend_pid())",
}


@contextmanager
def _read_back_meets(statement: str):
    """The first read of a committed device runs `statement`, which fails, instead."""
    met: list[bool] = []

    async def read_back(db, model, row_id):
        if not met:
            met.append(True)
            await db.execute(text(statement))
        return await _REAL_READ_BACK(db, model, row_id)

    with patch.object(inventory_service, "read_committed", read_back):
        yield met


@pytest.mark.parametrize("creator", CREATORS)
@pytest.mark.parametrize("fault", READ_BACK_FAULTS)
async def test_a_read_back_that_fails_after_the_commit_is_not_a_failed_create(
    client, sessions, lab, fault, creator
):
    """The device is stored in its group, so the answer is the success."""
    with _read_back_meets(READ_BACK_FAULTS[fault]) as met:
        assert await _create(client, lab, creator) == ("created", None)
    assert met == [True]
    assert await _stored(sessions) == {"new": ["No Pool"]}


async def test_the_answer_without_a_read_back_is_the_one_with_it(client, sessions, lab):
    """Every field of the answer but the ones that are each device's own is the same."""
    body = {"template_id": str(lab["device"]), "topology_type": "PHYSICAL"}
    with _read_back_meets("SELECT 1 / 0"):
        without = (await client.post("/devices", json={"name": "without", **body})).json()
    read_after = (await client.get(f"/devices/{without['id']}")).json()
    assert without == read_after
    assert without["template_name"] == "tpl"
    assert without["driver_name"] is not None
    assert without["created_at"] is not None


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "commit"])
async def test_the_rows_after_a_failed_read_back_are_imported(client, sessions, lab, dry_run):
    with _read_back_meets("SELECT 1 / 0") as met:
        report = (await _import(client, ["a", "b", "a"], False, dry_run)).json()
    assert met == [True]
    assert [r["action"] for r in report["rows"]] == ["create", "create", "update"]
    assert await _stored(sessions) == ({} if dry_run else {"a": ["No Pool"], "b": ["No Pool"]})


# ---- a second request ----


@contextmanager
def _around_the_membership(before=None, after=None):
    """The first create awaits `before()` once its device is inserted and before its
    membership's statement, and `after()` between that statement and its commit."""
    pending = [step for step in (before, after) if step is not None]

    async def add(db, device_id):
        if before in pending:
            pending.remove(before)
            await before()
        await _REAL_ADD(db, device_id)
        if after in pending:
            pending.remove(after)
            await after()

    with patch.object(inventory_service, "add_device_to_no_pool", add):
        yield pending


def _deletes():
    return [delete(DeviceGroup).where(DeviceGroup.name == "No Pool")]


def _renames():
    return [update(DeviceGroup).where(DeviceGroup.name == "No Pool").values(name="Renamed")]


def _deletes_and_makes_again():
    made = DeviceGroup.__table__.insert().values(id=uuid.uuid4(), name="No Pool")
    return [*_deletes(), made]


GROUP_WRITES = {
    "deleted": _deletes,
    "renamed": _renames,
    "deleted and made again": _deletes_and_makes_again,
}


@pytest.mark.parametrize("creator", CREATORS)
@pytest.mark.parametrize("write", GROUP_WRITES)
async def test_a_group_changed_before_the_membership_never_fails_the_create(
    client, sessions, lab, write, creator
):
    """The group is gone, renamed, or another one of the same name when the statement
    runs: the device is created, in the group that has the name then, if any."""

    async def change():
        await _run(sessions, *GROUP_WRITES[write]())

    with _around_the_membership(before=change) as pending:
        assert await _create(client, lab, creator) == ("created", None)
    assert pending == []
    groups = ["No Pool"] if write == "deleted and made again" else []
    assert await _stored(sessions) == {"new": groups}


async def _waiting_on_a_lock(sessions) -> None:
    """Return once a statement of another connection of this test waits for a lock: its
    connections alone carry its schema's name as their application name."""
    waits = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND application_name = current_setting('application_name')"
    )
    async with sessions() as s:
        while not await s.scalar(waits):
            await s.rollback()
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("creator", CREATORS)
@pytest.mark.parametrize("ends", ["committed", "rolled back"])
@pytest.mark.parametrize("write", GROUP_WRITES)
async def test_a_create_waits_for_a_change_of_the_group_under_way(
    client, sessions, lab, write, ends, creator
):
    """The change is open when the membership's statement runs, which waits for its end.
    Committed, it leaves a device that joined no group (one made again in the same change
    included); rolled back, a device in the group."""
    async with sessions() as other:
        for statement in GROUP_WRITES[write]():
            await other.execute(statement)
        create = asyncio.create_task(_create(client, lab, creator))
        await asyncio.wait_for(_waiting_on_a_lock(sessions), 10)
        assert not create.done()
        await (other.commit() if ends == "committed" else other.rollback())
        assert await asyncio.wait_for(create, 10) == ("created", None)
    assert await _stored(sessions) == {"new": [] if ends == "committed" else ["No Pool"]}


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_create_does_not_wait_for_an_edit_that_keeps_the_groups_name(
    client, sessions, lab, creator
):
    """Another request's open edit of the description holds up no create."""
    async with sessions() as other:
        await other.execute(update(DeviceGroup).values(description="edited"))
        assert await asyncio.wait_for(_create(client, lab, creator), 10) == ("created", None)
        assert await _stored(sessions) == {"new": ["No Pool"]}


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_group_delete_after_the_membership_waits_for_the_create(
    client, sessions, lab, creator
):
    """Between the membership's statement and the commit the group cannot go: its delete
    waits, then takes the membership with it and leaves the device."""
    deletes: list[asyncio.Task] = []

    async def start_the_delete():
        deletes.append(asyncio.create_task(_run(sessions, *_deletes())))
        await asyncio.wait_for(_waiting_on_a_lock(sessions), 10)
        assert not deletes[0].done()

    with _around_the_membership(after=start_the_delete) as pending:
        assert await _create(client, lab, creator) == ("created", None)
    assert pending == []
    await asyncio.wait_for(deletes[0], 10)
    assert await _stored(sessions) == {"new": []}


def _name_taken(creator: str, name: str):
    detail = f"Device with name '{name}' already exists"
    if creator in IMPORTS:
        return "failed", ("reject", detail)
    return "failed", (409, json.dumps({"detail": detail}, separators=(",", ":")))


# An import without the mode is not here: the row that comes second updates (INV-BULK-8).
RIVALS = ["device create", "create-only import row", "dynamic instance create"]


@pytest.mark.parametrize("second", RIVALS)
@pytest.mark.parametrize("first", RIVALS)
async def test_of_two_creates_of_one_name_exactly_one_stores_its_device(
    client, sessions, lab, first, second
):
    """Both start at the same moment, 40 times for each pair: one device in its group, and
    the other create is told that the name is taken."""
    expected = {}
    for i in range(40):
        name = f"twin-{i}"
        answers = await asyncio.gather(
            _create(client, lab, first, name), _create(client, lab, second, name)
        )
        lost = [_name_taken(creator, name) for creator in (first, second)]
        assert answers in [[("created", None), lost[1]], [lost[0], ("created", None)]]
        expected[name] = ["No Pool"]
    assert await _stored(sessions) == expected


async def test_a_file_beside_single_creates_of_its_names_stores_each_name_once(
    client, sessions, lab
):
    """50 rows and 50 single creates of the same names in the opposite order, in both
    modes: every name is one device in its group, created by exactly one of the two."""
    expected = {}
    for round_, create_only in enumerate([False, True] * 3):
        names = [f"file-{round_}-{i}" for i in range(50)]

        async def singles(names=names):
            return {n: await _create(client, lab, "device create", n) for n in reversed(names)}

        report, answers = await asyncio.gather(_import(client, names, create_only), singles())
        rows = {r["identity"]: (r["action"], r["reason"]) for r in report.json()["rows"]}
        for name in names:
            if rows[name] == ("create", None):
                assert answers[name] == _name_taken("device create", name)
                continue
            assert answers[name] == ("created", None)
            taken = _name_taken("import row", name)[1]
            # Without the mode the row updates the device, unless its own insert lost.
            assert rows[name] in ([taken] if create_only else [("update", None), taken])
        expected |= {name: ["No Pool"] for name in names}
    assert await _stored(sessions) == expected


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_create_that_fails_gives_its_name_to_the_one_that_waits(
    client, sessions, lab, creator
):
    """The first create holds the name and fails at its membership while another waits
    for the name: the second stores the device, in its group."""
    second: list[asyncio.Task] = []

    async def fail_once_the_other_waits():
        second.append(asyncio.create_task(_create(client, lab, "device create")))
        await asyncio.wait_for(_waiting_on_a_lock(sessions), 10)
        async with sessions() as s:
            await s.execute(text("SELECT 1 / 0"))

    with _around_the_membership(before=fail_once_the_other_waits):
        outcome, _ = await _create(client, lab, creator)
        assert outcome == "failed"
        assert await asyncio.wait_for(second[0], 10) == ("created", None)
    assert await _stored(sessions) == {"new": ["No Pool"]}


# ---- a request cut off ----

STEPS = ["the membership", "the membership, waiting", "the read", "the commit", "the read-back"]


@pytest.mark.parametrize("creator", CREATORS)
@pytest.mark.parametrize("step", STEPS)
async def test_a_create_cut_off_at_any_step_leaves_both_or_neither(
    client, sessions, lab, step, creator
):
    """The request's task is canceled just before each step that follows the device's
    insert, and while the membership's statement waits: before the commit nothing is
    stored, after it the device is stored in its group."""
    reached = asyncio.Event()

    async def stop(*_args, **_kwargs):
        reached.set()
        await asyncio.Event().wait()

    patches = {
        "the membership": patch.object(inventory_service, "add_device_to_no_pool", stop),
        "the read": patch.object(AsyncSession, "refresh", stop),
        "the commit": patch.object(AsyncSession, "commit", stop),
        "the read-back": patch.object(inventory_service, "read_committed", stop),
    }
    async with sessions() as other:
        if step == "the membership, waiting":
            await other.execute(_deletes()[0])
            create = asyncio.create_task(_create(client, lab, creator))
            await asyncio.wait_for(_waiting_on_a_lock(sessions), 10)
            create.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create
        else:
            with patches[step]:
                create = asyncio.create_task(_create(client, lab, creator))
                await asyncio.wait_for(reached.wait(), 10)
                create.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await create
    if step == "the read-back":
        assert await _stored(sessions) == {"new": ["No Pool"]}
        return
    await _assert_nothing_stored(sessions)
    assert await _create(client, lab, creator) == ("created", None)
    assert await _stored(sessions) == {"new": ["No Pool"]}
