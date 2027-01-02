"""Postgres-live proof that a create and a close of one dynamic request take turns
(INV-DYN-16, issue #2674).

Both write the request's row in `instance_requests` before they look at, or store, its
device, so on a real Postgres the one that comes second waits for the first one's
transaction:

- a create that has claimed the request and not committed makes a close wait, and the close
  answers the device the create then commits;
- a close that has not committed makes a create wait, and the create is refused with 410
  once it commits, or stores its device when it rolls back;
- a create whose generated name is taken rolls back, gives the request up, and claims it
  again before the next name: a close that got in between refuses it;
- a delete of a request's device takes the request before the device, as a create does, so
  the two cannot wait for each other;
- creates of one request, closes of it, and internal deletes of its device, all at once:
  nobody deadlocks, and after the last close and delete no device is left.

A transaction is held open by a third session with an uncommitted row under the unique
device name the create writes next. A step that must wait goes on only once Postgres
reports the backend waiting on a lock, so no step depends on timing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
Used-ledger scoping (docs/specs/TESTING.md, issue #819): every template and device carries a
random tag in its name and every request id is random; a foreign request, closed, and a
foreign instance device with an open one are seeded, every row not of the test is
snapshotted before and after and must be unchanged, and the test's rows are deleted.
"""

from __future__ import annotations

import asyncio
import random
import uuid

import pytest
from app.models.device import Device, DeviceStatus
from app.models.instance_request import InstanceRequest
from app.models.template import DeviceTemplate
from app.services.instance_request import close_and_find_device, close_request
from app.services.inventory_service import (
    create_dynamic_instance_device,
    delete_dynamic_instance_device,
    generated_device_name,
)
from fastapi import HTTPException
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

ROUNDS = 150


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS, pool_size=10)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _instance(name: str, template_id, request_id) -> Device:
    return Device(
        name=name,
        template_id=template_id,
        topology_type=TopologyType.CLOUD,
        status=DeviceStatus.RESERVED,
        field_data={},
        request_id=request_id,
    )


class _Lab:
    def __init__(self, session_factory, tag: str, template_id: uuid.UUID):
        self.sessions, self.tag, self.template_id = session_factory, tag, template_id
        self.requests: list[uuid.UUID] = []
        self.tasks: list[asyncio.Task] = []

    def request(self) -> uuid.UUID:
        self.requests.append(uuid.uuid4())
        return self.requests[-1]

    def start(self, work) -> tuple[asyncio.Task, asyncio.Future]:
        """Run `work(session)` in a task of its own; also the future of its backend's pid."""
        pid = asyncio.get_running_loop().create_future()

        async def run():
            async with self.sessions() as s:
                pid.set_result((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                return await work(s)

        self.tasks.append(asyncio.create_task(run()))
        return self.tasks[-1], pid

    def create(self, request_id, name=None, reservation_id=None):
        async def work(s):
            device = await create_dynamic_instance_device(
                s,
                self.template_id,
                reservation_id or uuid.uuid4(),
                name=name,
                field_data={},
                request_id=request_id,
            )
            return device.id

        return work

    async def blocked(self, pid: asyncio.Future) -> None:
        for _ in range(2000):
            async with self.sessions() as s:
                waiting = await s.scalar(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": await pid},
                )
            if waiting == "Lock":
                return
            await asyncio.sleep(0.005)
        pytest.fail("the backend never waited on a lock")

    async def devices(self, request_id) -> list[uuid.UUID]:
        async with self.sessions() as s:
            return list(await s.scalars(select(Device.id).where(Device.request_id == request_id)))


async def _others(s, lab: _Lab) -> tuple[dict, dict]:
    devices = await s.execute(
        select(Device.id, Device.name, Device.request_id, Device.updated_at).where(
            ~Device.name.contains(lab.tag)
        )
    )
    requests = await s.execute(
        select(InstanceRequest.request_id, InstanceRequest.closed_at).where(
            InstanceRequest.request_id.not_in(lab.requests)
        )
    )
    return {r[0]: tuple(r[1:]) for r in devices}, {r[0]: r[1] for r in requests}


@pytest.fixture
async def lab(session_factory):
    tag, foreign = uuid.uuid4().hex[:10], uuid.uuid4().hex[:10]
    closed, held = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as s:
        templates = [
            DeviceTemplate(
                name=f"pg-live-request-{t}",
                vendor="V",
                model="M",
                template_type="dynamic",
                sections=[],
            )
            for t in (tag, foreign)
        ]
        s.add_all(templates)
        await s.flush()
        s.add(_instance(f"pg-live-request-{foreign}-1", templates[1].id, held))
        s.add(InstanceRequest(request_id=held))
        await close_request(s, closed)
        await s.commit()
        lab = _Lab(session_factory, tag, templates[0].id)
        before = await _others(s, lab)
    assert closed in before[1] and held in before[1]
    try:
        yield lab
    finally:
        await asyncio.gather(*lab.tasks, return_exceptions=True)
        async with session_factory() as s:
            after = await _others(s, lab)
            await s.execute(delete(Device).where(Device.name.contains(tag)))
            await s.execute(delete(Device).where(Device.name.contains(foreign)))
            ours = [*lab.requests, closed, held]
            await s.execute(delete(InstanceRequest).where(InstanceRequest.request_id.in_(ours)))
            await s.execute(
                delete(DeviceTemplate).where(DeviceTemplate.id.in_([t.id for t in templates]))
            )
            await s.commit()
    assert after == before


async def test_a_close_waits_for_a_create_under_way_and_finds_its_device(lab):
    request_id, name = lab.request(), f"pg-live-request-{lab.tag}-held"
    async with lab.sessions() as holder:
        holder.add(_instance(name, lab.template_id, None))
        await holder.flush()
        create, create_pid = lab.start(lab.create(request_id, name))
        await lab.blocked(create_pid)
        close, close_pid = lab.start(lambda s: close_and_find_device(s, request_id))
        await lab.blocked(close_pid)
        await holder.rollback()
    device_id = await create
    assert await close == device_id
    assert await lab.devices(request_id) == [device_id]


@pytest.mark.parametrize("closes", [True, False])
async def test_a_create_waits_for_a_close_under_way(lab, closes):
    request_id = lab.request()
    async with lab.sessions() as closer:
        await close_request(closer, request_id)
        create, create_pid = lab.start(lab.create(request_id, f"pg-live-request-{lab.tag}-1"))
        await lab.blocked(create_pid)
        await (closer.commit() if closes else closer.rollback())
    if closes:
        with pytest.raises(HTTPException) as refused:
            await create
        assert refused.value.status_code == 410
        assert await lab.devices(request_id) == []
    else:
        device_id = await create
        assert await lab.devices(request_id) == [device_id]


async def test_a_create_claims_the_request_again_for_its_next_name(lab):
    """The first generated name is taken while the create waits to store it, so its insert
    is refused and rolled back. The close that waited gets the request then."""
    request_id, reservation_id = lab.request(), uuid.uuid4()
    first = generated_device_name(f"pg-live-request-{lab.tag}", reservation_id, 1)
    async with lab.sessions() as holder:
        holder.add(_instance(first, lab.template_id, None))
        await holder.flush()
        create, create_pid = lab.start(lab.create(request_id, None, reservation_id))
        await lab.blocked(create_pid)
        close, close_pid = lab.start(lambda s: close_and_find_device(s, request_id))
        await lab.blocked(close_pid)
        await holder.commit()
    created, found = await asyncio.gather(create, close, return_exceptions=True)
    if found is None:
        assert isinstance(created, HTTPException) and created.status_code == 410
        assert await lab.devices(request_id) == []
    else:
        assert created == found
        assert await lab.devices(request_id) == [found]


async def test_a_delete_takes_the_request_before_the_device(lab):
    """A create has claimed the request and waits to store its name, and the request has a
    device meanwhile. The delete of that device waits for the create before it touches the
    device's row: the other way round, the create would wait for that row in its turn."""
    request_id, reservation_id = lab.request(), uuid.uuid4()
    name = generated_device_name(f"pg-live-request-{lab.tag}", reservation_id, 1)
    async with lab.sessions() as holder:
        holder.add(_instance(name, lab.template_id, None))
        await holder.flush()
        create, create_pid = lab.start(lab.create(request_id, None, reservation_id))
        await lab.blocked(create_pid)
        async with lab.sessions() as s:
            there = _instance(f"pg-live-request-{lab.tag}-there", lab.template_id, request_id)
            s.add(there)
            await s.commit()
        remove, remove_pid = lab.start(lambda s: delete_dynamic_instance_device(s, there.id))
        await lab.blocked(remove_pid)
        await holder.rollback()
    created, removed = await asyncio.gather(create, remove, return_exceptions=True)
    assert removed == "deleted"
    # The create's insert is refused, since the request has a device; it then finds that
    # device, or the request closed if the delete was quicker.
    assert created == there.id or getattr(created, "status_code", None) == 410, created
    assert await lab.devices(request_id) == []


# Two deletes that read the device before either deleted it: the second changes no row, and
# SQLAlchemy warns.
@pytest.mark.filterwarnings("ignore:DELETE statement on table 'devices' expected to delete")
async def test_creates_closes_and_deletes_of_one_request_at_once_leave_nothing(lab):
    """Two deliveries of one create beside two teardowns, each of which closes the request
    and deletes the device it is told of."""
    rng = random.Random(2674)
    refused = stored = 0

    async def after(delay, work):
        await asyncio.sleep(delay)
        async with lab.sessions() as s:
            return await work(s)

    async def teardown(s, request_id):
        found = await close_and_find_device(s, request_id)
        if found is not None:
            assert await delete_dynamic_instance_device(s, found) in ("deleted", "not_found")
        return found

    for _ in range(ROUNDS):
        request_id = lab.request()
        reservation_id = uuid.uuid4()
        outcomes = await asyncio.gather(
            *(
                after(rng.uniform(0, 0.02), lab.create(request_id, None, reservation_id))
                for _ in range(2)
            ),
            *(after(rng.uniform(0, 0.03), lambda s: teardown(s, request_id)) for _ in range(2)),
            return_exceptions=True,
        )
        for outcome in outcomes[:2]:
            # 404: the teardown deleted the device between its commit and its read-back.
            if isinstance(outcome, HTTPException):
                assert outcome.status_code in (404, 410), outcome.detail
                refused += 1
            else:
                assert isinstance(outcome, uuid.UUID), outcome
                stored += 1
        assert not [o for o in outcomes[2:] if isinstance(o, BaseException)], outcomes
        assert await lab.devices(request_id) == []
    assert refused and stored
