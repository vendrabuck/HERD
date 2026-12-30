"""Postgres-live proof that POST /devices/status/batch is all or nothing (issue #1351,
INV-STATUS-10, INV-STATUS-11).

Through the real route with the request session on Postgres, on a used `devices`
table:

- a batch sets every listed row, and only the rows whose status changes get a new
  `updated_at` (a row already at the status is not written);
- a batch naming an id no row has writes nothing, whatever its position;
- a refusal raised after every row of the UPDATE was written, by a statement-level
  AFTER UPDATE trigger, and one raised at COMMIT, by a deferred constraint trigger,
  each on the batch's last row in id order, leaves every row of the batch as it was:
  the answer is 500 and no row moved, the rows the statement wrote before the
  refusal included;
- the row locks (INV-STATUS-11): two overlapping batches whose scans meet the rows in
  opposite orders (one steered to the primary key index, one to a sequential scan of
  rows stored against id order) both commit, because each locks in id order; and a
  device delete that commits while a batch naming it waits for the row is seen by
  the batch, which writes nothing and names the device, instead of writing the rest
  and answering 200;
- `only_from` (INV-STATUS-14): a status another session has written and not committed is
  the one the batch judges, once it is committed;
- `write_number` (INV-STATUS-15): the same of a number, so of two writes the one with the
  lower number changes nothing whichever has the row first; and a row that takes a number
  alone keeps its `updated_at`.

Each test of the last three waits on a row lock another session holds, and goes on only once
Postgres reports the backend waiting (`pg_stat_activity`), so no step depends on timing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name; a foreign template and two
foreign devices (one AVAILABLE, one RESERVED) are seeded under another tag; every
device it does not own is snapshotted (name, status, `updated_at`) before and after
each test and must be unchanged; its own and its seeded rows are deleted in a finally
each. The triggers are created and dropped by their own test; they fire on every
UPDATE of `inventory.devices` and raise only for a row whose name holds that test's
tag.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.template import DeviceTemplate
from app.services.inventory_service import set_device_statuses
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}
TOKEN = "pg-live-status-batch-token"
URL = "/devices/status/batch"

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:10]


async def _foreign_snapshot(session_factory, tag: str) -> dict:
    async with session_factory() as s:
        rows = await s.execute(
            select(Device.id, Device.name, Device.status, Device.updated_at).where(
                ~Device.name.contains(tag)
            )
        )
        return {row[0]: tuple(row[1:]) for row in rows}


async def _delete_named(session_factory, name_part: str) -> None:
    async with session_factory() as s:
        await s.execute(delete(Device).where(Device.name.contains(name_part)))
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name.contains(name_part)))
        await s.commit()


async def _seed(s, tag: str, names_and_statuses) -> list[uuid.UUID]:
    template = DeviceTemplate(name=f"pg-live-tpl-{tag}", vendor="V", model="M", sections=[])
    s.add(template)
    await s.flush()
    rows = [
        Device(
            name=f"pg-live-{name}-{tag}",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            status=status,
            field_data={},
        )
        for name, status in names_and_statuses
    ]
    s.add_all(rows)
    await s.flush()
    return [r.id for r in rows]


@pytest.fixture
async def lab(session_factory, tag):
    """Four own devices (three AVAILABLE, one RESERVED) and two foreign ones; every
    device not of this test is snapshotted, and this test's are deleted."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        own = await _seed(
            s,
            tag,
            [
                ("a", DeviceStatus.AVAILABLE),
                ("b", DeviceStatus.AVAILABLE),
                ("c", DeviceStatus.AVAILABLE),
                ("held", DeviceStatus.RESERVED),
            ],
        )
        await _seed(
            s,
            foreign_tag,
            [("free", DeviceStatus.AVAILABLE), ("busy", DeviceStatus.RESERVED)],
        )
        await s.commit()
    try:
        before = await _foreign_snapshot(session_factory, tag)
        assert {status for _, status, _ in before.values()} >= {
            DeviceStatus.AVAILABLE,
            DeviceStatus.RESERVED,
        }
        try:
            yield own
        finally:
            await _delete_named(session_factory, tag)
            assert await _foreign_snapshot(session_factory, tag) == before
    finally:
        await _delete_named(session_factory, foreign_tag)


@pytest.fixture
async def client(session_factory, monkeypatch):
    async def pg_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.delenv("HERD_FAULT_INJECTION", raising=False)
    app.dependency_overrides[get_db] = pg_db
    # A refused statement reaches the client as the 500 a caller sees.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _rows(session_factory, ids) -> dict[uuid.UUID, tuple]:
    async with session_factory() as s:
        rows = await s.execute(
            select(Device.id, Device.status, Device.updated_at).where(Device.id.in_(ids))
        )
        return {row[0]: tuple(row[1:]) for row in rows}


async def _post(client, ids, status="RESERVED", **more) -> httpx.Response:
    return await client.post(
        URL,
        json={"device_ids": [str(i) for i in ids], "status": status, **more},
        headers={"X-Internal-Token": TOKEN},
    )


async def test_every_listed_row_takes_the_status_and_only_changed_rows_are_written(
    client, session_factory, lab
):
    before = await _rows(session_factory, lab)
    resp = await _post(client, lab)
    assert resp.status_code == 200, resp.text
    after = await _rows(session_factory, lab)
    assert {status for status, _ in after.values()} == {DeviceStatus.RESERVED}
    held = lab[3]
    assert after[held] == before[held]
    for device_id in lab[:3]:
        assert after[device_id][1] > before[device_id][1]


@pytest.mark.parametrize("position", [0, 2, 4])
async def test_an_unknown_id_writes_nothing_on_a_used_table(client, session_factory, lab, position):
    ids = list(lab)
    unknown = uuid.uuid4()
    ids.insert(position, unknown)
    before = await _rows(session_factory, lab)
    resp = await _post(client, ids)
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error": "devices_not_found", "device_ids": [str(unknown)]}}
    assert await _rows(session_factory, lab) == before


@pytest.fixture(params=["after-statement", "deferred-to-commit"])
async def refusing_trigger(request, session_factory, lab, tag):
    """A trigger on inventory.devices that raises for an UPDATE of this test's
    `-refuse` row: either once the whole UPDATE statement wrote every row (a
    statement-level AFTER trigger reading the transition table), or at COMMIT (a
    deferred constraint trigger). The batch is the three AVAILABLE rows, which the
    UPDATE all writes; the refused row is its last in id order."""
    last = max(lab[:3], key=str)
    async with session_factory() as s:
        await s.execute(
            text("UPDATE inventory.devices SET name = name || '-refuse' WHERE id = :id"),
            {"id": last},
        )
        await s.commit()
    function = f"inventory.pg_live_status_refuse_{tag}"
    trigger = f"pg_live_status_refuse_{tag}"
    if request.param == "after-statement":
        body = f"""
            BEGIN
              IF EXISTS (
                SELECT 1 FROM written WHERE strpos(name, '{tag}-refuse') > 0
              ) THEN
                RAISE EXCEPTION 'pg-live refusal' USING ERRCODE = '23514';
              END IF;
              RETURN NULL;
            END"""
        create = (
            f"CREATE TRIGGER {trigger} AFTER UPDATE ON inventory.devices"
            f" REFERENCING NEW TABLE AS written FOR EACH STATEMENT EXECUTE FUNCTION {function}()"
        )
    else:
        body = f"""
            BEGIN
              IF strpos(NEW.name, '{tag}-refuse') > 0 THEN
                RAISE EXCEPTION 'pg-live refusal' USING ERRCODE = '23514';
              END IF;
              RETURN NULL;
            END"""
        create = (
            f"CREATE CONSTRAINT TRIGGER {trigger} AFTER UPDATE ON inventory.devices"
            f" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    async with session_factory() as s:
        await s.execute(
            text(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $${body}$$")
        )
        await s.execute(text(create))
        await s.commit()
    try:
        yield last
    finally:
        async with session_factory() as s:
            await s.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON inventory.devices"))
            await s.execute(text(f"DROP FUNCTION IF EXISTS {function}()"))
            await s.commit()


async def test_a_refusal_on_the_last_row_leaves_every_row_as_it_was(
    client, session_factory, lab, refusing_trigger
):
    before = await _rows(session_factory, lab)
    resp = await _post(client, lab[:3])
    assert resp.status_code == 500
    assert "pg-live refusal" not in resp.text
    assert await _rows(session_factory, lab) == before
    assert refusing_trigger in before


# --- the row locks (INV-STATUS-11) -------------------------------------------------------

# Plan settings that steer the batch's SELECT: one engine whose sessions can only use
# the primary key index, one whose sessions can only scan the table in storage order.
_BY_INDEX = {"enable_seqscan": "off", "enable_bitmapscan": "off"}
_BY_STORAGE = {"enable_indexscan": "off", "enable_indexonlyscan": "off", "enable_bitmapscan": "off"}


@pytest.fixture
async def steered():
    """Two session factories on their own engines, steered by `_BY_INDEX` and
    `_BY_STORAGE`, disposed after the test."""
    engines = [
        create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": "inventory", **plan}}
        )
        for plan in (_BY_INDEX, _BY_STORAGE)
    ]
    yield [async_sessionmaker(e, expire_on_commit=False) for e in engines]
    for e in engines:
        await e.dispose()


async def _backend_pid(s) -> int:
    return (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _wait_until_blocked(session_factory, pid: int) -> None:
    """Return once backend `pid` waits on a lock. Each read is its own transaction, since
    a transaction keeps the first `pg_stat_activity` it reads."""
    for _ in range(2000):
        async with session_factory() as s:
            waiting = (
                await s.execute(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid},
                )
            ).scalar_one_or_none()
        if waiting == "Lock":
            return
        await asyncio.sleep(0.005)
    pytest.fail(f"backend {pid} never waited on a lock")


async def _three_rows_stored_against_id_order(session_factory, tag: str) -> list[uuid.UUID]:
    """Three own AVAILABLE devices stored in descending id order, so a sequential scan
    meets them last id first while the index meets them first id first; returned in
    ascending id order. They are inserted largest id first, one flush each; a layout the
    heap did not keep (the insert went to free space elsewhere) is deleted and tried
    again, at most ten times."""
    async with session_factory() as s:
        template = DeviceTemplate(
            name=f"pg-live-tpl-order-{tag}", vendor="V", model="M", sections=[]
        )
        s.add(template)
        await s.commit()
        template_id = template.id
    for attempt in range(10):
        ids = sorted((uuid.uuid4() for _ in range(3)), reverse=True)
        async with session_factory() as s:
            for n, device_id in enumerate(ids):
                s.add(
                    Device(
                        id=device_id,
                        name=f"pg-live-order-{attempt}-{n}-{tag}",
                        template_id=template_id,
                        topology_type=TopologyType.PHYSICAL,
                        status=DeviceStatus.AVAILABLE,
                        field_data={},
                    )
                )
                await s.flush()
            await s.commit()
        async with session_factory() as s:
            stored = (
                await s.execute(
                    text("SELECT id FROM inventory.devices WHERE id = ANY(:ids) ORDER BY ctid"),
                    {"ids": ids},
                )
            ).scalars()
            if list(stored) == ids:
                return sorted(ids)
            await s.execute(delete(Device).where(Device.id.in_(ids)))
            await s.commit()
    pytest.fail("could not store three rows against id order")


async def _plan(session_factory, ids) -> str:
    async with session_factory() as s:
        rows = await s.execute(
            text("EXPLAIN SELECT id FROM inventory.devices WHERE id = ANY(:ids) FOR UPDATE"),
            {"ids": ids},
        )
        return "\n".join(rows.scalars())


async def test_overlapping_batches_lock_in_id_order_and_both_commit(
    session_factory, steered, lab, tag
):
    """A third session holds the middle row. Batch A, on the index, locks the first
    row and waits for the middle one; batch B, scanning in storage order (last id
    first), starts once A waits. Locking in id order, B waits for the first row, which
    A holds, so when the middle row is let go A finishes and then B does. Locking in
    scan order, B would take the last row and wait for the middle one, A would then
    wait for B's last row, and Postgres would abort one batch as a deadlock."""
    by_index, by_storage = steered
    first, middle, last = await _three_rows_stored_against_id_order(session_factory, tag)
    batch = [first, middle, last]
    assert "Index Scan" in await _plan(by_index, batch)
    assert "Seq Scan" in await _plan(by_storage, batch)

    async def run(factory, status, pid_box: asyncio.Future):
        async with factory() as s:
            pid_box.set_result(await _backend_pid(s))
            return await set_device_statuses(s, batch, status)

    loop = asyncio.get_running_loop()
    async with session_factory() as holder:
        await holder.execute(select(Device.id).where(Device.id == middle).with_for_update())
        a_pid, b_pid = loop.create_future(), loop.create_future()
        a = asyncio.create_task(run(by_index, DeviceStatus.RESERVED, a_pid))
        await _wait_until_blocked(session_factory, await a_pid)
        b = asyncio.create_task(run(by_storage, DeviceStatus.MAINTENANCE, b_pid))
        await _wait_until_blocked(session_factory, await b_pid)
        await holder.rollback()
    assert await asyncio.gather(a, b) == [([], batch, None), ([], batch, None)]
    rows = await _rows(session_factory, batch)
    assert {status for status, _ in rows.values()} == {DeviceStatus.MAINTENANCE}


async def _wait_until_it_blocks(session_factory, pid: int) -> None:
    """Return once some backend waits for a row that backend `pid` has written."""
    for _ in range(2000):
        async with session_factory() as s:
            blocked = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE :pid = ANY(pg_blocking_pids(pid))"
                    ),
                    {"pid": pid},
                )
            ).scalar_one()
        if blocked:
            return
        await asyncio.sleep(0.005)
    pytest.fail("the batch never waited for the row")


async def test_a_delete_committed_while_the_batch_waits_writes_nothing_and_is_named(
    client, session_factory, lab
):
    """A second session deletes device b and holds its transaction open; the batch
    [a, b] starts and waits for b's row. When the delete commits, the batch's locking
    read finds b gone, so it writes nothing and answers 404 naming b. Read without the
    lock, the batch would see b, its UPDATE would wait for b, skip the deleted row,
    write a alone, and answer 200 for both."""
    a, b = lab[0], lab[1]
    before = await _rows(session_factory, [a])
    async with session_factory() as deleter:
        deleter_pid = await _backend_pid(deleter)
        await deleter.execute(delete(Device).where(Device.id == b))
        request = asyncio.create_task(_post(client, [a, b]))
        await _wait_until_it_blocks(session_factory, deleter_pid)
        await deleter.commit()
    resp = await request
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": {"error": "devices_not_found", "device_ids": [str(b)]}}
    assert await _rows(session_factory, [a, b]) == before


@pytest.mark.parametrize(
    ("was", "written", "ends"),
    [
        ("RESERVED", "MAINTENANCE", "MAINTENANCE"),
        ("RESERVED", "OFFLINE", "OFFLINE"),
        ("AVAILABLE", "RESERVED", "AVAILABLE"),
    ],
)
async def test_only_from_judges_the_status_a_write_under_way_leaves(
    client, session_factory, lab, was, written, ends
):
    """Another session has set the device's status and has not committed. A read shows the
    status before it; the batch waits and judges the one after it. So an admin's status set
    at that moment stands, and a RESERVED under way is seen."""
    device = lab[3] if was == "RESERVED" else lab[0]
    async with session_factory() as other:
        pid = await _backend_pid(other)
        await other.execute(update(Device).where(Device.id == device).values(status=written))
        assert (await _rows(session_factory, [device]))[device][0] == DeviceStatus(was)
        request = asyncio.create_task(
            _post(client, [device], status="AVAILABLE", only_from="RESERVED")
        )
        await _wait_until_it_blocks(session_factory, pid)
        await other.commit()
    resp = await request
    assert resp.status_code == 200, resp.text
    assert (await _rows(session_factory, [device]))[device][0] == DeviceStatus(ends)


async def _status_and_number(session_factory, device) -> tuple:
    async with session_factory() as s:
        row = await s.execute(
            select(Device.status, Device.status_write_number).where(Device.id == device)
        )
        return tuple(row.one())


@pytest.mark.parametrize("late_status", ["RESERVED", "AVAILABLE"])
@pytest.mark.parametrize("late_has_the_row_first", [True, False])
async def test_of_two_writes_at_once_the_higher_number_stands(
    client, session_factory, lab, late_status, late_has_the_row_first
):
    """The batch that waits for the row judges the number the other one left there."""
    newer_status = {"RESERVED": "AVAILABLE", "AVAILABLE": "RESERVED"}[late_status]
    device = lab[0] if late_status == "RESERVED" else lab[3]
    late, newer = (late_status, newer_status, 7), (newer_status, late_status, 8)
    first, second = (late, newer) if late_has_the_row_first else (newer, late)

    async with session_factory() as other:
        pid = await _backend_pid(other)
        status, _, number = first
        await other.execute(
            update(Device)
            .where(Device.id == device)
            .values(status=status, status_write_number=number)
        )
        status, only_from, number = second
        request = asyncio.create_task(
            _post(client, [device], status, only_from=only_from, write_number=number)
        )
        await _wait_until_it_blocks(session_factory, pid)
        await other.commit()
    resp = await request
    assert resp.json()["newer_number"] == (None if late_has_the_row_first else 8)
    assert await _status_and_number(session_factory, device) == (DeviceStatus(newer_status), 8)


async def test_a_row_that_takes_the_number_alone_keeps_its_updated_at(client, session_factory, lab):
    """`updated_at` says when the device was changed, and its status was not."""
    before = await _rows(session_factory, lab)
    resp = await _post(client, lab, "RESERVED", only_from="OFFLINE", write_number=9)
    assert resp.json()["device_ids"] == [str(lab[3])]
    assert await _rows(session_factory, lab) == before
    for device in lab:
        assert (await _status_and_number(session_factory, device))[1] == 9
