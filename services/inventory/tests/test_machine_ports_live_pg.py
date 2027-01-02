"""Postgres-live proof of a dynamic instance's ports and of a hypervisor's switch device when
two requests meet, and of migration 0031 on a used database (issue #2653; INV-DYN-13,
INV-DYN-14, INV-TPL-19, INV-TPL-36, INV-TPL-37, INV-HYP-18 to INV-HYP-20).

SQLite has one writer and no row locks, so none of this can be seen there. Through the real
routes, each request on a connection of its own:

- two and more creates of one instance at the same moment store one device with the whole
  list of ONE of them, and answer that device to all;
- a delete of an instance beside an admin's port create, or beside an edit of one of its
  ports, leaves no port of a device that is gone;
- of two hypervisors that name one device at once, one gets it;
- a naming beside the device's delete, beside another driver for its template, and beside
  another type for its driver ends with a named `Layer 2 Switch` or with the other change,
  never with both;
- a port template's delete beside a dynamic template that starts to name it, likewise; and
  the refused delete leaves every other row as it was;
- a change of the switch device waits for execution's hold read and gives up after a
  second;
- services that start at the same moment store one "Network card";
- the downgrade and the upgrade of 0031 change no value of any row, with hypervisors,
  dynamic templates, and instances of every status stored, by hand-added ports too.

A race is run ROUNDS times, and each round checks what is stored. Env contract identical to
the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED). Each test runs in a scratch
schema of its own, with rows it does not touch beside its own (docs/specs/TESTING.md).
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.models.device import Device, DeviceStatus
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services.live_ledger import ROW_BUSY_DETAIL, hold_recipe
from app.services.network_card import (
    NETWORK_CARD_TEMPLATE_ID,
    PORT_TEMPLATE_UNKNOWN_DETAIL,
    ensure_network_card_template,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._machine_lab import INTERNAL, L2, open_lab

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

ROUNDS = 25
CARD = str(NETWORK_CARD_TEMPLATE_ID)
MIGRATION = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "0031_machine_ports_and_hypervisor_switch.py"
)


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def pg():
    """An engine on a scratch schema."""
    async with scratch_schema(PG_DSN, Base.metadata, "machine_ports") as schema:
        engine = create_async_engine(
            PG_DSN, pool_size=12, connect_args={"server_settings": {"search_path": schema}}
        )
        await assert_connected_schema(engine, schema)
        yield engine
        await engine.dispose()


@pytest.fixture
async def lab(pg):
    """The lab, with rows no test touches, which must be as they were at the end."""
    sessions = async_sessionmaker(pg, expire_on_commit=False)
    with (
        patch("app.routers.devices.assert_device_deletable", AsyncMock()),
        patch("app.services.port_service.assert_port_uncabled", AsyncMock()),
        patch("app.services.hypervisor_service.validate_secret_exists", AsyncMock()),
    ):
        async with open_lab(sessions, tag=f"-{uuid.uuid4().hex[:6]}") as made:
            bridge = await made.device("foreign bridge")
            await made.hypervisor("foreign", switch_device_id=uuid.UUID(bridge["id"]))
            eth = await made.template("foreign eth", "port")
            template = await made.dynamic("foreign vm", port_template_id=eth["id"])
            await made.machine(template["id"], "f1", "f2")
            # "Network card" is no foreign row: the startup test stores it again.
            foreign = {
                table: {row for row in rows if CARD not in row}
                for table, rows in (await _rows(pg)).items()
            }
            yield made
            now = await _rows(pg)
    assert {table: rows & now[table] for table, rows in foreign.items()} == foreign


TABLES = ("devices", "ports", "device_templates", "hypervisors", "driver_packages")
NEW_COLUMNS = ("switch_device_id", "port_template_id", "ports_reported")


async def _rows(pg, leave_out: tuple[str, ...] = ()) -> dict[str, set[str]]:
    """Every row of the tables as text, without the columns named."""
    found = {}
    async with pg.connect() as conn:
        for table in TABLES:
            cut = "".join(f" - '{column}'" for column in leave_out)
            rows = await conn.execute(text(f"SELECT (to_jsonb(x){cut})::text FROM {table} x"))
            found[table] = {row for (row,) in rows}
    return found


async def _orphans(lab) -> int:
    async with lab.sessions() as db:
        known = select(Device.id)
        stmt = select(func.count()).select_from(Port).where(Port.device_id.not_in(known))
        return (await db.execute(stmt)).scalar()


async def test_creates_of_one_instance_at_one_moment_store_one_list(lab):
    template = await lab.dynamic()
    lists = [("a", "b"), ("a", "b"), ("c",), (), ("a", "b", "c", "d")]
    for n in range(ROUNDS):
        fields = {"request_id": str(uuid.uuid4()), "reservation_id": str(uuid.uuid4())}
        if n % 2:
            fields["name"] = f"given {n}"
        made = await asyncio.gather(*(lab.machine(template["id"], *c, **fields) for c in lists))
        assert len({m["id"] for m in made}) == 1
        stored = tuple(await lab.port_names(made[0]["id"]))
        assert stored in lists
        assert {m["port_count"] for m in made} == {len(stored)}


async def test_instances_of_one_reservation_at_one_moment_keep_their_own_cards(lab):
    """Their generated names collide, so the losers store their lists again."""
    template = await lab.dynamic()
    for _ in range(ROUNDS):
        fields = {"reservation_id": str(uuid.uuid4())}
        made = await asyncio.gather(
            *(lab.machine(template["id"], f"x{n}", f"y{n}", **fields) for n in range(4))
        )
        assert len({m["name"] for m in made}) == 4
        for n, machine in enumerate(made):
            assert await lab.port_names(machine["id"]) == [f"x{n}", f"y{n}"]


@pytest.mark.parametrize("beside", ["add", "add many", "edit"])
async def test_a_deleted_instance_leaves_no_port(lab, beside):
    """Beside an admin who adds ports to an instance whose recipe reported none, or who
    edits a reported one: both answers are the routes' own, and nothing is left."""
    template = await lab.dynamic()
    answers = set()
    for n in range(ROUNDS):
        machine = await lab.machine(template["id"], *(("a", "b") if beside == "edit" else ()))
        path = f"/devices/{machine['id']}/ports"
        if beside == "edit":
            port = (await lab.ports(machine["id"]))[0]["id"]
            write = lab.send("PUT", f"/ports/{port}", json={"field_data": {}})
        elif beside == "add":
            write = lab.send("POST", path, json={"name": "h", "template_id": CARD})
        else:
            body = {"name_prefix": "h", "starting_index": 0, "instances": 3, "template_id": CARD}
            write = lab.send("POST", f"{path}/bulk", json=body)

        async def remove():
            # A few milliseconds later each round, so the two meet at different steps.
            await asyncio.sleep((n % 10) / 1000)
            await lab.send("DELETE", f"/devices/{machine['id']}/internal", 204, headers=INTERNAL)

        written, _ = await asyncio.gather(write, remove())
        answers.add(written.status_code)
        assert written.status_code in (200, 201, 404), written.text
        assert await lab.ports(machine["id"]) == []
        assert await _orphans(lab) == 0
    assert answers


async def test_of_two_hypervisors_that_name_one_device_one_gets_it(lab):
    ids = [await lab.hypervisor(f"h{n}") for n in range(3)]
    for n in range(ROUNDS):
        device = (await lab.device(f"d{n}"))["id"]
        body = {"switch_device_id": device}
        made = await asyncio.gather(*(lab.send("PUT", f"/hypervisors/{i}", json=body) for i in ids))
        assert sorted(r.status_code for r in made) == [200, 409, 409], [r.text for r in made]
        for refused in (r for r in made if r.status_code == 409):
            assert "already names this device as its switch" in refused.json()["detail"]
        named = [
            (await lab.send("GET", f"/hypervisors/{i}")).json()["switch_device_id"] for i in ids
        ]
        assert named.count(device) == 1


@pytest.mark.parametrize("beside", ["delete", "the template's driver", "the driver's type"])
async def test_a_naming_beside_a_change_of_the_device(lab, beside):
    hypervisor = f"/hypervisors/{await lab.hypervisor('h')}"
    other = await lab.driver("Management")
    seen = set()
    for n in range(ROUNDS):
        device = await lab.device(f"d{n}")
        path, change = {
            "delete": (f"/devices/{device['id']}", ("DELETE", {})),
            "the template's driver": (
                f"/templates/{device['template_id']}",
                ("PUT", {"json": {"driver_id": other}}),
            ),
            "the driver's type": (
                f"/drivers/{device['driver_id']}",
                ("PUT", {"json": {"connection_type": "Management"}}),
            ),
        }[beside]

        async def changed():
            await asyncio.sleep((n % 5) / 1000)
            return await lab.send(change[0], path, **change[1])

        naming, other_change = await asyncio.gather(
            lab.send("PUT", hypervisor, json={"switch_device_id": device["id"]}), changed()
        )
        outcome = (naming.status_code, other_change.status_code)
        done = 204 if beside == "delete" else 200
        assert outcome in ((200, 409), (422, done)), (naming.text, other_change.text)
        seen.add(outcome)
        named = (await lab.send("GET", hypervisor)).json()["switch_device_id"]
        if outcome[0] == 200:
            read = (await lab.send("GET", f"/devices/{device['id']}", 200)).json()
            assert (named, read["connection_type"]) == (device["id"], L2)
            await lab.send("PUT", hypervisor, 200, json={"switch_device_id": None})
        else:
            assert named is None
    assert seen


async def test_a_naming_after_the_deletes_question_is_still_an_answer_in_words(lab):
    """The foreign key refuses the delete then, and the hypervisor is named as before. Here
    and not on SQLite, whose tables may lack this key: SQLAlchemy leaves a constraint it
    once added with ALTER out of every later CREATE TABLE of the process."""
    device = (await lab.device("d"))["id"]
    await lab.hypervisor("h", switch_device_id=uuid.UUID(device))
    with patch("app.routers.devices.refuse_delete_of_a_switch", AsyncMock()):
        resp = await lab.send("DELETE", f"/devices/{device}", 409)
    assert resp.json()["detail"] == (
        f"Cannot delete device: hypervisor '{lab.name('h')}' names it as its switch"
    )
    await lab.send("GET", f"/devices/{device}", 200)


async def test_a_port_templates_delete_beside_a_template_that_names_it(lab):
    template = await lab.dynamic()
    path = f"/templates/{template['id']}"
    for n in range(ROUNDS):
        eth = (await lab.template(f"eth {n}", "port"))["id"]

        async def remove():
            await asyncio.sleep((n % 5) / 1000)
            return await lab.send("DELETE", f"/templates/{eth}")

        naming, removal = await asyncio.gather(
            lab.send("PUT", path, json={"port_template_id": eth}), remove()
        )
        outcome = (naming.status_code, removal.status_code)
        assert outcome in ((200, 409), (422, 204)), (naming.text, removal.text)
        if outcome[0] == 200:
            assert removal.json()["detail"] == (
                "Cannot delete template: dynamic templates still name it for their ports"
            )
            await lab.send("PUT", path, 200, json={"port_template_id": None})


async def test_a_naming_waits_for_an_open_delete_of_the_port_template(lab):
    """And then answers that it does not exist, in its own words, with nothing stored."""
    eth = (await lab.template("eth", "port"))["id"]
    template = await lab.dynamic()
    path = f"/templates/{template['id']}"
    refs = {key: template[key] for key in ("driver_id", "hypervisor_id", "sections")}
    body = {"name": lab.name("new"), "template_type": "dynamic", "port_template_id": eth, **refs}
    async with lab.sessions() as other:
        await other.execute(delete(DeviceTemplate).where(DeviceTemplate.id == uuid.UUID(eth)))
        writes = [
            asyncio.create_task(lab.send("PUT", path, json={"port_template_id": eth})),
            asyncio.create_task(lab.send("POST", "/templates", json=body)),
        ]
        done, _ = await asyncio.wait(writes, timeout=0.5)
        assert not done
        await other.commit()
    for resp in await asyncio.gather(*writes):
        assert (resp.status_code, resp.json()["detail"]) == (422, PORT_TEMPLATE_UNKNOWN_DETAIL)
    assert (await lab.send("GET", path, 200)).json()["port_template_id"] is None


async def test_a_refused_delete_of_a_port_template_changes_no_row(pg, lab):
    """The one a template names, the one a port is made from, and "Network card"."""
    eth, fiber = [(await lab.template(n, "port"))["id"] for n in ("eth", "fiber")]
    await lab.dynamic("naming", port_template_id=eth)
    other = await lab.dynamic("made", port_template_id=fiber)
    await lab.machine(other["id"], "a")
    await lab.send("PUT", f"/templates/{other['id']}", 200, json={"port_template_id": None})
    before = await _rows(pg)
    for template_id, words in (
        (eth, "still name it"),
        (fiber, "ports still"),
        (CARD, "network cards"),
    ):
        resp = await lab.send("DELETE", f"/templates/{template_id}", 409)
        assert words in resp.json()["detail"]
    # The foreign key alone refuses it too, and the answer is the same sentence.
    from app.services import template_service

    counts = AsyncMock(side_effect=[None, await _named_refusal()])
    with patch.object(template_service, "_refuse_while_referenced", counts):
        await lab.send("DELETE", f"/templates/{eth}", 409)
    assert counts.await_count == 2
    assert await _rows(pg) == before


async def _named_refusal():
    from app.services.template_service import TEMPLATE_NAMED_DETAIL
    from fastapi import HTTPException

    return HTTPException(status_code=409, detail=TEMPLATE_NAMED_DETAIL)


async def test_a_change_of_the_switch_device_waits_for_an_open_create(lab):
    one, two = [(await lab.device(n))["id"] for n in ("one", "two")]
    template = await lab.dynamic()
    path = f"/hypervisors/{template['hypervisor_id']}"
    await lab.send("PUT", path, 200, json={"switch_device_id": one})
    ids = uuid.UUID(template["id"]), uuid.UUID(template["hypervisor_id"])
    async with lab.sessions() as create:
        assert (await hold_recipe(create, *ids))["hypervisor_found"]
        for value in (two, None):
            resp = await lab.send("PUT", path, 409, json={"switch_device_id": value})
            assert resp.json()["detail"] == ROW_BUSY_DETAIL
    resp = await lab.send("PUT", path, 200, json={"switch_device_id": two})
    assert resp.json()["switch_device_id"] == two


async def test_services_that_start_together_store_one_network_card(lab):
    for taken in (False, True):
        async with lab.sessions() as db:
            # No port is made from it here: the foreign instance has a port template of its own.
            await db.execute(
                delete(DeviceTemplate).where(DeviceTemplate.id == NETWORK_CARD_TEMPLATE_ID)
            )
            if taken:
                db.add(
                    DeviceTemplate(
                        name="Network card",
                        template_type="port",
                        sections=[{"name": "S", "fields": []}],
                    )
                )
            await db.commit()
        await asyncio.gather(*(ensure_network_card_template(lab.sessions) for _ in range(6)))
        async with lab.sessions() as db:
            stmt = select(DeviceTemplate.name).where(DeviceTemplate.name.startswith("Network"))
            names = sorted((await db.execute(stmt)).scalars())
        assert names == (["Network card", "Network card (2)"] if taken else ["Network card"])


async def test_the_migration_changes_no_row_there_is(pg, lab):
    """Down and up again over every kind of row: each column 0030 has keeps its value, and
    the new ones are null and false. What was named is forgotten by the downgrade."""
    template = await lab.dynamic("t", port_template_id=(await lab.template("eth", "port"))["id"])
    for n, status in enumerate(DeviceStatus):
        machine = await lab.machine(template["id"], *(("a",) if n % 2 else ()))
        path = f"/devices/{machine['id']}"
        await lab.send(
            "POST", f"{path}/status", 200, json={"status": status.value}, headers=INTERNAL
        )
        if not n % 2:
            await lab.send("POST", f"{path}/ports", 201, json={"name": "h", "template_id": CARD})
    spec = importlib.util.spec_from_file_location("migration_0031", MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def run(step):
        def inside(conn):
            with Operations.context(MigrationContext.configure(conn)):
                step()

        async with pg.begin() as conn:
            await conn.run_sync(inside)

    first = await _rows(pg)
    kept = await _rows(pg, NEW_COLUMNS)
    assert first != kept
    try:
        for _ in range(2):
            await run(migration.downgrade)
            assert await _rows(pg) == kept
            await run(migration.upgrade)
            assert await _rows(pg, NEW_COLUMNS) == kept
            async with pg.connect() as conn:
                for table, column, value in (
                    ("hypervisors", "switch_device_id", None),
                    ("device_templates", "port_template_id", None),
                    ("devices", "ports_reported", False),
                ):
                    found = await conn.execute(text(f"SELECT DISTINCT {column} FROM {table}"))
                    assert [tuple(row) for row in found] == [(value,)]
    finally:
        # The lab compares its foreign rows as they were stored, so the names go back.
        await _put_back(pg, first)


async def _put_back(pg, rows: dict[str, set[str]]) -> None:
    async with pg.begin() as conn:
        for table, columns in (
            ("hypervisors", "switch_device_id"),
            ("device_templates", "port_template_id"),
            ("devices", "ports_reported"),
        ):
            for row in rows[table]:
                await conn.execute(
                    text(
                        f"UPDATE {table} t SET {columns} = s.{columns} "
                        f"FROM jsonb_populate_record(NULL::{table}, CAST(:row AS jsonb)) s "
                        "WHERE t.id = s.id"
                    ),
                    {"row": row},
                )
