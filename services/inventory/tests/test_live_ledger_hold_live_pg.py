"""Postgres-live proof that an admin write which asks execution for live ledger rows and
execution's hold read of a create are serialized on the template or hypervisor row
(issues #2004 and #2005; DYN-HOLD-2, DYN-HOLD-3).

The four writes: a dynamic template's driver change and its hypervisor change
(`update_template`, INV-TPL-33), a dynamic template delete (`delete_template`,
INV-TPL-19), and a hypervisor delete (`delete_hypervisor`, INV-HYP-7). Each takes its
template's or hypervisor's row `FOR UPDATE`, makes its local counts, asks execution
(`live_ledger.live_rows`), and commits. A create commits its ledger row and then makes
the hold read (`live_ledger.hold_recipe`), which takes the template row and the row's
hypervisor row `FOR SHARE`.

Execution's side runs on the same cluster: the ask is replaced by a count of the live
rows in `execution.dynamic_instances` (the query of execution's `count_live_rows`, in
its own transaction, as execution's route runs it), and a create's ledger row is an
INSERT committed there. For each write, both orders:

- the write first: its ask counts 0 and it waits, holding its row; the create commits
  its row and its hold read then waits on the lock (Postgres reports it waiting); the
  write commits, and the hold read sees it: another driver, another hypervisor, the
  template gone, or the hypervisor gone. So a create the ask did not count never runs
  a recipe step against the old values;
- the create first: its hold read holds the row `FOR SHARE`; the write waits on the
  lock; once the hold read's transaction ends, the write's ask counts the committed
  row and the write is refused with its 409, changing nothing.

And the bounds: a second write on a row a first one holds across its ask answers 409
`ROW_BUSY_DETAIL` after `ADMIN_LOCK_TIMEOUT_MS` while the first still holds it, and a
hold read that waits past its lock timeout raises the lock timeout the route answers
503 (that timeout shortened for the test).

A step that must wait goes on only once Postgres reports the backend waiting on a lock
(`pg_stat_activity`), so no step depends on timing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED); the database must hold the migrated `inventory` and
`execution` schemas. Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
inventory row this suite writes carries a random tag in its name and every ledger row
it writes is remembered by request id; a foreign dynamic template, its driver and
hypervisor, and foreign live and DESTROYED ledger rows naming them are seeded; every
template, driver, hypervisor, and ledger row the test does not own is snapshotted before
and after each test and must be unchanged; its own and its seeded rows are deleted in a
finally each.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from app.schemas.template import TemplateUpdate
from app.services import live_ledger
from app.services.hypervisor_service import delete_hypervisor
from app.services.live_ledger import (
    DRIVER_LIVE_ROWS_DETAIL,
    HYPERVISOR_DELETE_LIVE_ROWS_DETAIL,
    HYPERVISOR_LIVE_ROWS_DETAIL,
    ROW_BUSY_DETAIL,
    TEMPLATE_LIVE_ROWS_DETAIL,
    hold_recipe,
    is_lock_timeout,
)
from app.services.template_service import delete_template, update_template
from fastapi import HTTPException
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory". The ledger is named with its schema.
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

WRITES = ("driver change", "hypervisor change", "template delete", "hypervisor delete")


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


async def _seed_recipe(s, tag: str, prefix: str) -> dict[str, uuid.UUID]:
    """Two Hypervisor-type drivers, two hypervisors, and a dynamic template on the
    first of each."""
    drivers = [
        DriverPackage(
            name=f"{prefix}-drv{n}-{tag}",
            connection_type="Hypervisor",
            filename="recipe.zip",
            storage_key=f"{prefix}/{tag}/{n}",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="pg-live",
        )
        for n in (1, 2)
    ]
    hypervisors = [
        Hypervisor(
            name=f"{prefix}-hv{n}-{tag}",
            endpoint="https://pve.example:8006",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
        )
        for n in (1, 2)
    ]
    s.add_all([*drivers, *hypervisors])
    await s.flush()
    template = DeviceTemplate(
        name=f"{prefix}-dyn-{tag}",
        vendor="V",
        model="M",
        template_type="dynamic",
        sections=[],
        driver_id=drivers[0].id,
        hypervisor_id=hypervisors[0].id,
    )
    s.add(template)
    await s.flush()
    return {
        "template": template.id,
        "driver": drivers[0].id,
        "other_driver": drivers[1].id,
        "hypervisor": hypervisors[0].id,
        "other_hypervisor": hypervisors[1].id,
    }


async def _ledger_row(session_factory, template_id, hypervisor_id, status="CREATING"):
    """A create's ledger row, committed in execution's schema; returns its request id."""
    request_id = uuid.uuid4()
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO execution.dynamic_instances "
                "(id, request_id, reservation_id, template_id, hypervisor_id, status) "
                "VALUES (:id, :request_id, :reservation_id, :template_id, :hypervisor_id, :status)"
            ),
            {
                "id": uuid.uuid4(),
                "request_id": request_id,
                "reservation_id": uuid.uuid4(),
                "template_id": template_id,
                "hypervisor_id": hypervisor_id,
                "status": status,
            },
        )
        await s.commit()
    return request_id


async def _ledger(session_factory) -> dict:
    async with session_factory() as s:
        rows = await s.execute(
            text(
                "SELECT request_id, template_id, hypervisor_id, status, instance_ref, device_id "
                "FROM execution.dynamic_instances"
            )
        )
        return {row[0]: tuple(row[1:]) for row in rows}


async def _inventory(session_factory, tag: str) -> dict:
    """Every template, driver, and hypervisor whose name does not carry `tag`."""
    async with session_factory() as s:
        templates = await s.execute(
            select(
                DeviceTemplate.id,
                DeviceTemplate.name,
                DeviceTemplate.driver_id,
                DeviceTemplate.hypervisor_id,
                DeviceTemplate.updated_at,
            ).where(~DeviceTemplate.name.contains(tag))
        )
        drivers = await s.execute(
            select(DriverPackage.id, DriverPackage.name, DriverPackage.updated_at).where(
                ~DriverPackage.name.contains(tag)
            )
        )
        hypervisors = await s.execute(
            select(Hypervisor.id, Hypervisor.name, Hypervisor.updated_at).where(
                ~Hypervisor.name.contains(tag)
            )
        )
        return {
            "templates": {row[0]: tuple(row[1:]) for row in templates},
            "drivers": {row[0]: tuple(row[1:]) for row in drivers},
            "hypervisors": {row[0]: tuple(row[1:]) for row in hypervisors},
        }


async def _delete_tagged(session_factory, tag: str, request_ids) -> None:
    async with session_factory() as s:
        if request_ids:
            await s.execute(
                text("DELETE FROM execution.dynamic_instances WHERE request_id = ANY(:ids)"),
                {"ids": list(request_ids)},
            )
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name.contains(tag)))
        await s.execute(delete(Hypervisor).where(Hypervisor.name.contains(tag)))
        await s.execute(delete(DriverPackage).where(DriverPackage.name.contains(tag)))
        await s.commit()


@pytest.fixture
async def lab(session_factory, tag):
    """This test's recipe; a foreign recipe with foreign ledger rows in every status;
    every row not of this test snapshotted before and after, and this test's deleted.
    The test appends the request id of every ledger row it writes to lab["rows"]."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        own = await _seed_recipe(s, tag, "pg-live-hold")
        foreign = await _seed_recipe(s, foreign_tag, "pg-live-hold-foreign")
        await s.commit()
    foreign_rows = [
        await _ledger_row(session_factory, foreign["template"], foreign["hypervisor"], status)
        for status in ("CREATING", "ACTIVE", "DESTROYED")
    ]
    own["rows"] = []
    try:
        inventory_before = await _inventory(session_factory, tag)
        ledger_before = await _ledger(session_factory)
        assert set(foreign_rows) <= set(ledger_before)
        try:
            yield own
        finally:
            await _delete_tagged(session_factory, tag, own["rows"])
            assert await _inventory(session_factory, tag) == inventory_before
            assert await _ledger(session_factory) == ledger_before
    finally:
        await _delete_tagged(session_factory, foreign_tag, foreign_rows)


@pytest.fixture
async def started(lab):
    """Tasks a test starts; each is awaited before the test's rows are deleted."""
    tasks: list[asyncio.Task] = []
    yield tasks
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class _Execution:
    """Execution's live-count route on the same cluster: each ask counts the live rows
    in its own transaction, reports the count on `asked`, and answers only once
    `release` is set."""

    def __init__(self, session_factory):
        self._session_factory = session_factory
        self.asked: asyncio.Queue[int] = asyncio.Queue()
        self.release = asyncio.Event()

    async def live_rows(self, *, template_id=None, hypervisor_id=None) -> int:
        column = "template_id" if template_id is not None else "hypervisor_id"
        key = template_id if template_id is not None else hypervisor_id
        async with self._session_factory() as s:
            count = (
                await s.execute(
                    text(
                        f"SELECT count(*) FROM execution.dynamic_instances "
                        f"WHERE {column} = :key AND status IN ('CREATING', 'ACTIVE')"
                    ),
                    {"key": key},
                )
            ).scalar_one()
        await self.asked.put(count)
        await self.release.wait()
        return count


@pytest.fixture
def execution(session_factory, monkeypatch):
    stub = _Execution(session_factory)
    monkeypatch.setattr(live_ledger, "live_rows", stub.live_rows)
    return stub


async def _backend_pid(s) -> int:
    return (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _wait_until_blocked(session_factory, pid: int) -> None:
    """Return once backend `pid` waits on a lock. Each read is its own transaction."""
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


async def _write(session_factory, lab: dict, write: str, pid_box: asyncio.Future):
    async with session_factory() as s:
        pid_box.set_result(await _backend_pid(s))
        if write == "driver change":
            return await update_template(
                s, lab["template"], TemplateUpdate(driver_id=lab["other_driver"])
            )
        if write == "hypervisor change":
            return await update_template(
                s, lab["template"], TemplateUpdate(hypervisor_id=lab["other_hypervisor"])
            )
        if write == "template delete":
            return await delete_template(s, lab["template"])
        return await delete_hypervisor(s, lab["other_hypervisor"])


def _row_hypervisor(lab: dict, write: str) -> uuid.UUID:
    """The hypervisor the create's row names: the one the hypervisor delete removes
    (no template names it; the row's template moved off it), else the template's."""
    return lab["other_hypervisor"] if write == "hypervisor delete" else lab["hypervisor"]


async def _hold(session_factory, lab: dict, write: str, pid_box: asyncio.Future):
    async with session_factory() as s:
        pid_box.set_result(await _backend_pid(s))
        return await hold_recipe(s, lab["template"], _row_hypervisor(lab, write))


async def _stored(session_factory, lab: dict):
    async with session_factory() as s:
        template = (
            await s.execute(
                select(DeviceTemplate.driver_id, DeviceTemplate.hypervisor_id).where(
                    DeviceTemplate.id == lab["template"]
                )
            )
        ).one_or_none()
        hypervisor = await s.get(Hypervisor, lab["other_hypervisor"])
        return template, hypervisor is not None


@pytest.mark.parametrize("write", WRITES)
async def test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it(
    session_factory, lab, execution, started, write
):
    """The write asks first and counts 0; the create's row is committed after that, and
    its hold read waits on the write's row lock; once the write commits, the hold read
    answers what it committed, before any recipe step could run."""
    loop = asyncio.get_running_loop()
    write_pid, hold_pid = loop.create_future(), loop.create_future()
    write_task = asyncio.create_task(_write(session_factory, lab, write, write_pid))
    started.append(write_task)
    assert await asyncio.wait_for(execution.asked.get(), 30) == 0

    lab["rows"].append(
        await _ledger_row(session_factory, lab["template"], _row_hypervisor(lab, write))
    )
    hold_task = asyncio.create_task(_hold(session_factory, lab, write, hold_pid))
    started.append(hold_task)
    await _wait_until_blocked(session_factory, await hold_pid)
    assert not write_task.done()

    execution.release.set()
    written = await write_task
    held = await hold_task
    assert written
    if write == "driver change":
        assert held == {
            "template_found": True,
            "driver_id": lab["other_driver"],
            "hypervisor_id": lab["hypervisor"],
            "hypervisor_found": True,
        }
    elif write == "hypervisor change":
        assert held == {
            "template_found": True,
            "driver_id": lab["driver"],
            "hypervisor_id": lab["other_hypervisor"],
            "hypervisor_found": True,
        }
    elif write == "template delete":
        assert held == {
            "template_found": False,
            "driver_id": None,
            "hypervisor_id": None,
            "hypervisor_found": True,
        }
    else:
        assert held == {
            "template_found": True,
            "driver_id": lab["driver"],
            "hypervisor_id": lab["hypervisor"],
            "hypervisor_found": False,
        }


@pytest.mark.parametrize("write", WRITES)
async def test_an_open_hold_read_makes_the_write_wait_then_count_the_row(
    session_factory, lab, execution, started, write
):
    """The create's row is committed and its hold read holds the rows FOR SHARE; the
    write waits on its row lock; once the hold read's transaction ends, the write's ask
    counts the row and the write is refused with its 409, changing nothing."""
    loop = asyncio.get_running_loop()
    execution.release.set()
    lab["rows"].append(
        await _ledger_row(session_factory, lab["template"], _row_hypervisor(lab, write))
    )
    before = await _stored(session_factory, lab)
    write_pid = loop.create_future()
    async with session_factory() as hold_session:
        held = await hold_recipe(hold_session, lab["template"], _row_hypervisor(lab, write))
        assert held == {
            "template_found": True,
            "driver_id": lab["driver"],
            "hypervisor_id": lab["hypervisor"],
            "hypervisor_found": True,
        }
        write_task = asyncio.create_task(_write(session_factory, lab, write, write_pid))
        started.append(write_task)
        await _wait_until_blocked(session_factory, await write_pid)
        assert execution.asked.empty()
    with pytest.raises(HTTPException) as excinfo:
        await write_task
    detail = {
        "driver change": DRIVER_LIVE_ROWS_DETAIL,
        "hypervisor change": HYPERVISOR_LIVE_ROWS_DETAIL,
        "template delete": TEMPLATE_LIVE_ROWS_DETAIL,
        "hypervisor delete": HYPERVISOR_DELETE_LIVE_ROWS_DETAIL,
    }[write]
    assert (excinfo.value.status_code, excinfo.value.detail) == (409, detail)
    assert execution.asked.get_nowait() == 1
    assert await _stored(session_factory, lab) == before


@pytest.mark.parametrize("write", WRITES)
async def test_a_second_write_on_a_held_row_answers_busy_while_the_first_asks(
    session_factory, lab, execution, started, write
):
    """While a write holds its row across its ask, a second write of the same row waits
    at most ADMIN_LOCK_TIMEOUT_MS for it and answers 409 ROW_BUSY_DETAIL; the first is
    still holding the row, then commits."""
    loop = asyncio.get_running_loop()
    first = asyncio.create_task(_write(session_factory, lab, write, loop.create_future()))
    started.append(first)
    assert await asyncio.wait_for(execution.asked.get(), 30) == 0
    with pytest.raises(HTTPException) as excinfo:
        # Bounded here too, so a lock wait with no timeout fails the test, not hangs it.
        await asyncio.wait_for(_write(session_factory, lab, write, loop.create_future()), 30)
    assert (excinfo.value.status_code, excinfo.value.detail) == (409, ROW_BUSY_DETAIL)
    assert not first.done()
    execution.release.set()
    assert await first


async def test_a_hold_read_past_its_lock_wait_raises_the_lock_timeout(
    session_factory, lab, execution, started, monkeypatch
):
    """A hold read that waits on a held row longer than RECIPE_HOLD_LOCK_TIMEOUT_MS
    (shortened here to 200 ms) raises the lock timeout, which the route answers 503."""
    monkeypatch.setattr(live_ledger, "RECIPE_HOLD_LOCK_TIMEOUT_MS", 200)
    loop = asyncio.get_running_loop()
    first = asyncio.create_task(_write(session_factory, lab, "driver change", loop.create_future()))
    started.append(first)
    assert await asyncio.wait_for(execution.asked.get(), 30) == 0
    with pytest.raises(DBAPIError) as excinfo:
        await _hold(session_factory, lab, "driver change", loop.create_future())
    assert is_lock_timeout(excinfo.value)
    execution.release.set()
    assert await first
