"""Postgres-live proof of the rehearsal of templates and the devices that use them (issue
#2610, INV-BULK-32). SQLite has one writer at a time, so it shows neither a second request
beside a rehearsal nor a connection that is lost under one.

Through the real routes, each request's session on its own connection:

- generated documents (`_rehearsal_sets.py`): the rehearsal says of each row what the two
  real create-only imports then report, and every table is as it was before it;
- a row the database itself refuses, in either list, by a trigger;
- a second request on the same names, started at each step of a rehearsal: the two real
  imports, another rehearsal, a device created under a planned name, and a template
  renamed into one. The second request always gets what it gets alone, once the rehearsal
  has ended; the rehearsal says of each name either that it is free or that it is taken;
- a rename that crosses the rehearsal, a stored template its device rows use renamed to a
  new template name of the document, and two bulk adds that cross without any rehearsal:
  PostgreSQL refuses one of the two, and a refused request answers in words (INV-ERR-1);
- a rehearsal that is cut off, by its task or by its server process: nothing is stored,
  no transaction stays open, and the names are free at once.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test runs in a scratch schema of its own (issue #2245), so a
whole table's content is the test's own.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections import Counter
from contextvars import ContextVar

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.template import DeviceTemplate
from app.services import bulk_service
from herd_common import rehearsal
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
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

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a010", "role": "admin", "username": "pg"}
UNAVAILABLE = "the database was unavailable or busy; run the import again"

# Generated documents, and rounds of each race, few enough for the gate.
GENERATED_SETS = 60
RACE_ROUNDS = 24
# Rounds of a deadlock, each of which lasts PostgreSQL's `deadlock_timeout` (1 s) or two.
DEADLOCK_ROUNDS = 2
DEADLOCK = {
    "detail": "Another request held what this one needed; nothing was stored. Send it again"
}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "rehearsal") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    await assert_connected_schema(engine, schema)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await seeded(factory)
    yield factory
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


def _template(name: str) -> dict:
    row = {"name": name, "driver_name": "Drv", "vendor": "V", "model": "M"}
    return {**row, "sections": SECTIONS}


def _device(name: str, template_name: str) -> dict:
    row = {"name": name, "template_name": template_name, "topology_type": "PHYSICAL"}
    return {**row, "field_data": {"ip": "192.0.2.1"}}


def _ends(report: dict) -> list[str | None]:
    """The reason of each row, None for one that creates."""
    assert all((r["action"] == "create") == (r["reason"] is None) for r in report["rows"])
    return [row["reason"] for row in report["rows"]]


def _refused(name: str) -> str:
    return f"its template {name!r} was refused in the same file"


async def _names(sessions) -> set[str]:
    async with sessions() as db:
        return {
            name
            for model in (Device, DeviceTemplate)
            for name in (await db.execute(select(model.name))).scalars()
        }


async def test_a_rehearsal_says_of_each_row_what_the_two_imports_say(client, sessions):
    seen = Counter()
    for seed in range(GENERATED_SETS):
        await seeded(sessions)
        seen += await compared(client, sessions, *generated(random.Random(1000 + seed)))
    assert (
        min(
            seen["templates create"],
            seen["devices created on a template of the document"],
            seen["refused with its template"],
            seen["refused with its template, which is stored"],
        )
        >= 10
    ), seen


async def test_a_row_the_database_refuses_ends_alone_in_either_list(client, sessions):
    async with sessions() as db:
        await db.execute(
            text(
                "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.name LIKE 'boom%' THEN RAISE EXCEPTION USING ERRCODE = '40001'; "
                "END IF; RETURN NEW; END $$"
            )
        )
        for table in ("device_templates", "devices"):
            await db.execute(
                text(
                    f"CREATE TRIGGER refuse BEFORE INSERT ON {table} "
                    "FOR EACH ROW EXECUTE FUNCTION refuse()"
                )
            )
        await db.commit()
    before = await tables(sessions)
    joint = await rehearsed(
        client,
        [_template("New"), _template("boom"), _template("Other")],
        [
            _device("a", "New"),
            _device("b", "boom"),
            _device("boom c", "New"),
            _device("d", "Other"),
        ],
    )
    assert _ends(joint["templates"]) == [None, UNAVAILABLE, None]
    assert _ends(joint["devices"]) == [None, _refused("boom"), UNAVAILABLE, None]
    assert await tables(sessions) == before


# A second request ---------------------------------------------------------------------

STEPS = (
    "with the rehearsal",
    "the template is judged",
    "the template is created",
    "the templates are done",
    "the first device is created",
    "the last device is created",
)
_REHEARSING: ContextVar[bool] = ContextVar("rehearsing", default=False)


class _Steps:
    """Runs `act` once, when the rehearsal of a round reaches its step."""

    def __init__(self, monkeypatch):
        self.step = self.act = None
        self.devices = 0
        for name in ("_create_only_refusal", "create_template", "create_device"):
            monkeypatch.setattr(bulk_service, name, self._watched(getattr(bulk_service, name)))
        rows = bulk_service._import_device_rows

        async def device_rows(*args, **kwargs):
            await self._reach("the templates are done")
            return await rows(*args, **kwargs)

        monkeypatch.setattr(bulk_service, "_import_device_rows", device_rows)

    def set(self, step: str, act) -> None:
        self.step, self.act, self.devices = step, act, 0

    async def _reach(self, step: str) -> None:
        if _REHEARSING.get() and step == self.step:
            self.step = None
            await self.act()

    def _watched(self, real):
        async def watched(*args, **kwargs):
            result = await real(*args, **kwargs)
            if real.__name__ == "create_template":
                await self._reach("the template is created")
            elif real.__name__ == "create_device":
                self.devices += _REHEARSING.get()
                await self._reach(f"the {('first', 'last')[self.devices > 1]} device is created")
            elif args[1] is DeviceTemplate:
                await self._reach("the template is judged")
            return result

        return watched

    @staticmethod
    async def rehearse(client, *document) -> dict:
        _REHEARSING.set(True)
        return await rehearsed(client, *document)


async def _waits_for_a_lock(sessions, schema: str) -> bool:
    async with sessions() as db:
        return bool(
            await db.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name = :schema AND wait_event_type = 'Lock'"
                ),
                {"schema": schema},
            )
        )


async def _two_imports(client, templates, devices, first):
    """Both of them create every row: the rehearsal stored nothing."""
    return [
        await imported(client, "templates", templates),
        await imported(client, "devices", devices),
    ]


async def _other_rehearsal(client, templates, devices, first):
    joint = await rehearsed(client, templates, devices)
    return [joint["templates"], joint["devices"]]


async def _device_create(client, templates, devices, first):
    body = {"name": devices[0]["name"], "template_id": first["Twin"], "topology_type": "CLOUD"}
    resp = await client.post("/devices", json=body)
    assert resp.status_code == 201, resp.text


async def _rename(client, templates, devices, first):
    path = f"/templates/{first['renamed']}"
    resp = await client.put(path, json={"name": templates[0]["name"]})
    assert resp.status_code == 200, resp.text


_RIVALS = {
    "the two imports": _two_imports,
    "another rehearsal": _other_rehearsal,
    "a device create": _device_create,
    "a rename": _rename,
}


@pytest.mark.parametrize("rival", _RIVALS)
async def test_beside_another_request_on_its_names(client, sessions, schema, monkeypatch, rival):
    """The rehearsal goes on once the rival is answered or waits for one of its locks, so
    in each round the two overlap at the round's step. Another rehearsal comes as from
    another process: in this one it would wait in the queue, which PostgreSQL does not show
    (INV-BULK-33)."""
    monkeypatch.setattr(rehearsal, "_queue", lambda turn: asyncio.Lock())
    steps, waited, met = _Steps(monkeypatch), 0, Counter()
    for n in range(RACE_ROUNDS):
        template, held, free = f"T{n}", f"T{n} a", f"T{n} b"
        document = [_template(template)], [_device(held, template), _device(free, template)]
        ids = {}
        async with sessions() as db:
            ids["Twin"] = str(
                await db.scalar(select(DeviceTemplate.id).where(DeviceTemplate.name == "Twin"))
            )
        if rival == "a rename":
            made = await imported(client, "templates", [_template(f"{template} old")])
            assert made["created"] == 1
            async with sessions() as db:
                old = select(DeviceTemplate.id).where(DeviceTemplate.name == f"{template} old")
                ids["renamed"] = str(await db.scalar(old))
        before = await _names(sessions)
        started: list[asyncio.Task] = []

        async def start(wait: bool = True):
            started.append(asyncio.create_task(_RIVALS[rival](client, *document, ids)))
            while wait and not started[0].done():
                if await _waits_for_a_lock(sessions, schema):
                    nonlocal waited
                    waited += 1
                    return

        step = STEPS[n % len(STEPS)]
        if step == "with the rehearsal":
            await start(wait=False)
        else:
            steps.set(step, start)
        joint = await asyncio.wait_for(asyncio.create_task(steps.rehearse(client, *document)), 30)
        answer = await asyncio.wait_for(started[0], 30)

        [of_template] = _ends(joint["templates"])
        of_devices = _ends(joint["devices"])
        taken = f"Template with name '{template}' already exists"
        names_taken = [f"Device with name '{name}' already exists" for name in (held, free)]
        if of_template is None:
            expected = [None, None]
            if rival == "a device create" and of_devices[0] is not None:
                expected = [names_taken[0], None]
            assert of_devices == expected
        else:
            assert rival in ("the two imports", "a rename") and of_template == taken
            for reason, name_taken in zip(of_devices, names_taken, strict=True):
                assert reason == _refused(template) or (
                    rival == "the two imports" and reason == name_taken
                )
        stored = {
            "the two imports": {template, held, free},
            "another rehearsal": set(),
            "a device create": {held},
            "a rename": {template},
        }[rival]
        assert await _names(sessions) - before == stored
        if answer is not None:
            assert [_ends(report) for report in answer] == [[None], [None, None]]
        met["taken" if of_template or of_devices[0] else "free"] += 1
    assert waited, "no rival ever waited for the rehearsal"
    if rival != "another rehearsal":
        assert met["taken"] and met["free"]


async def _waits_past_the_deadlock_check(sessions, schema: str) -> None:
    """Until a request has waited for a lock longer than `deadlock_timeout`: PostgreSQL
    looks for a deadlock once in each wait, so that request is not the one refused."""
    waited = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = :schema "
        "AND wait_event_type = 'Lock' AND clock_timestamp() - query_start > "
        "current_setting('deadlock_timeout')::interval + interval '200 ms'"
    )
    async with asyncio.timeout(20):
        while True:
            async with sessions() as db:
                if await db.scalar(waited, {"schema": schema}):
                    return
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("refused", ["the rename", "the rehearsal"])
async def test_a_rename_that_crosses_a_rehearsal(client, sessions, schema, monkeypatch, refused):
    """The rehearsal holds `New` and then wants `Old`; the rename holds `Old` and wants
    `New`. PostgreSQL looks for a deadlock once in each wait, `deadlock_timeout` after it
    began, and refuses the request that finds one: the rename when the rehearsal waits
    before that moment of the rename's wait, else the rehearsal's row."""
    steps = _Steps(monkeypatch)
    for n in range(DEADLOCK_ROUNDS):
        new, old, device = f"New {n}", f"Old {n}", f"d{n}"
        assert (await imported(client, "templates", [_template(old)]))["created"] == 1
        async with sessions() as db:
            stored = select(DeviceTemplate.id).where(DeviceTemplate.name == old)
            path = f"/templates/{await db.scalar(stored)}"
        before = await tables(sessions)
        started: list[asyncio.Task] = []

        async def rename():
            started.append(asyncio.create_task(client.put(path, json={"name": new})))
            async with asyncio.timeout(20):
                while not await _waits_for_a_lock(sessions, schema):
                    assert not started[0].done(), "the rename did not wait"
            if refused == "the rehearsal":
                await _waits_past_the_deadlock_check(sessions, schema)

        steps.set("the template is created", rename)
        document = [_template(new)], [_device(device, old), _device(f"{device} new", new)]
        joint = await asyncio.wait_for(asyncio.create_task(steps.rehearse(client, *document)), 30)
        answer = await asyncio.wait_for(started[0], 30)

        assert _ends(joint["templates"]) == [None]
        if refused == "the rename":
            assert _ends(joint["devices"]) == [None, None]
            assert (answer.status_code, answer.json()) == (409, DEADLOCK)
            assert await tables(sessions) == before
            answer = await client.put(path, json={"name": new})
        else:
            assert _ends(joint["devices"]) == [UNAVAILABLE, None]
        assert (answer.status_code, answer.json()["name"]) == (200, new)
        assert {new, device} & await _names(sessions) == {new}


async def test_two_bulk_adds_that_cross_answer_in_words(client, sessions, schema):
    """The same devices added to one group in opposite orders, without a rehearsal: a
    second session takes the other order's part, so the two cross in every round."""
    assert (await client.post("/device-groups", json={"name": "G"})).status_code == 201
    async with sessions() as db:
        group = await db.scalar(select(DeviceGroup.id).where(DeviceGroup.name == "G"))
        template = await db.scalar(select(DeviceTemplate.id).where(DeviceTemplate.name == "Twin"))
        devices = [
            Device(name=f"add {n}", template_id=template, topology_type="PHYSICAL") for n in "ab"
        ]
        db.add_all(devices)
        await db.commit()
        a, b = (device.id for device in devices)
    before = await tables(sessions)
    body = {"device_ids": [str(a), str(b)]}
    path = f"/device-groups/{group}/devices/bulk"
    async with sessions() as other:
        other.add(DeviceGroupDevice(device_group_id=group, device_id=b))
        await other.flush()
        request = asyncio.create_task(client.post(path, json=body))
        async with asyncio.timeout(20):
            while not await _waits_for_a_lock(sessions, schema):
                assert not request.done(), "the add did not wait"
        other.add(DeviceGroupDevice(device_group_id=group, device_id=a))
        await asyncio.wait_for(other.flush(), 20)
        answer = await asyncio.wait_for(request, 20)
        await other.rollback()
    assert (answer.status_code, answer.json()) == (409, DEADLOCK)
    assert await tables(sessions) == before
    again = await client.post(path, json=body)
    assert (again.status_code, again.json()) == (200, {"added": 2, "skipped": 0})


# A rehearsal that is cut off ------------------------------------------------------------


async def _open_transactions(sessions, schema: str) -> int:
    async with sessions() as db:
        return await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :schema "
                "AND state <> 'idle' AND pid <> pg_backend_pid()"
            ),
            {"schema": schema},
        )


async def _nothing_is_left(client, sessions, schema, before, document) -> None:
    async with asyncio.timeout(10):
        while await _open_transactions(sessions, schema):
            await asyncio.sleep(0.01)
    assert await tables(sessions) == before
    async with asyncio.timeout(10):
        reports = await _two_imports(client, *document, None)
    assert [_ends(report) for report in reports] == [[None], [None, None]]


_DOCUMENT = [_template("New")], [_device("a", "New"), _device("b", "New")]


@pytest.mark.parametrize("step", STEPS[1:])
async def test_a_canceled_rehearsal_leaves_nothing(client, sessions, schema, monkeypatch, step):
    before, steps = await tables(sessions), _Steps(monkeypatch)
    reached = asyncio.Event()

    async def hold():
        reached.set()
        await asyncio.Event().wait()

    steps.set(step, hold)
    request = asyncio.create_task(steps.rehearse(client, *_DOCUMENT))
    await asyncio.wait_for(reached.wait(), 20)
    assert await _open_transactions(sessions, schema) == 1
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    await _nothing_is_left(client, sessions, schema, before, _DOCUMENT)


@pytest.mark.parametrize("step", STEPS[1:])
async def test_a_rehearsal_whose_connection_is_lost_leaves_nothing(
    client, sessions, schema, monkeypatch, step
):
    before, steps = await tables(sessions), _Steps(monkeypatch)

    async def lose():
        async with sessions() as db:
            await db.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE application_name = :schema AND pid <> pg_backend_pid()"
                ),
                {"schema": schema},
            )

    steps.set(step, lose)

    async def send():
        _REHEARSING.set(True)
        files = {"file": ("f", json.dumps(dict(zip(("templates", "devices"), _DOCUMENT))))}
        return await client.post("/import/rehearsal", files=files)

    resp = await asyncio.wait_for(asyncio.create_task(send()), 30)
    if step == "the first device is created":
        # The next row meets the loss, as a row of an import does.
        assert _ends(resp.json()["devices"]) == [None, UNAVAILABLE]
    else:
        # The loss is met outside any row: by the read of the templates, or at the end.
        assert resp.status_code == 500
    await _nothing_is_left(client, sessions, schema, before, _DOCUMENT)
