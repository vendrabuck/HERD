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
  refusal included.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name; a foreign template and two
foreign devices (one AVAILABLE, one RESERVED) are seeded under another tag; every
device it does not own is snapshotted (name, status, `updated_at`) before and after
each test and must be unchanged; its own and its seeded rows are deleted in a finally
each. The triggers are created and dropped by their own test and refuse only a row
whose name holds that test's tag.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.template import DeviceTemplate
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import delete, select, text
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


async def _post(client, ids, status="RESERVED") -> httpx.Response:
    return await client.post(
        URL,
        json={"device_ids": [str(i) for i in ids], "status": status},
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
