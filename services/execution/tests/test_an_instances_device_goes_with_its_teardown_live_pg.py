"""Postgres-live proof that a create and the teardown of its row leave nothing when they
meet, on the real `execution.dynamic_instances` table (issue #2674, DYN-DESTROY-18).

The table of test_an_instances_device_goes_with_its_teardown.py runs on SQLite, one
statement at a time. Here each side has connections of its own, so the compare-and-swaps
decide, in both orders:

- the create names its device and makes its row ACTIVE while the teardown has the answer
  about that device on its way: the teardown goes on from there and finishes both;
- the teardown retires the row first: the create's write loses, and it undoes what it made;
- a create and a teardown started together, `ROUNDS` times, each of their requests to
  inventory waiting a random moment before it is served and before it is answered, and
  every third create killed at a random step: no device, no machine, and a DESTROYED row.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
Used-ledger scoping (docs/specs/TESTING.md, issue #819): every reservation and request id is
random; a foreign live row with a device and a foreign one with none are seeded, every
dynamic_instances row not of the test is snapshotted before and after and must be unchanged,
and the test's rows and runs are deleted.
"""

from __future__ import annotations

import asyncio
import random
import uuid

import pytest
from app.models.dynamic_instance import DynamicInstance
from app.models.execution_run import ExecutionRun
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._instance_lab import STEPS, Killed, Lab, handling

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = [
    pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or ""),
    pytest.mark.usefixtures("real_instance_request_close"),
]

EXECUTION_SCHEMA = "execution"
ROUNDS = 60


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def sessions():
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": "5s"}},
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _others(sessions, own: list[uuid.UUID]) -> dict:
    columns = DynamicInstance.__table__.columns
    async with sessions() as db:
        rows = await db.execute(select(*columns).where(DynamicInstance.request_id.not_in(own)))
        return {row.id: tuple(row) for row in rows}


@pytest.fixture
async def new_lab(sessions):
    """Makes the labs of a test; their rows are the test's own."""
    labs: list[Lab] = []
    foreign = [
        DynamicInstance(
            request_id=uuid.uuid4(),
            reservation_id=uuid.uuid4(),
            template_id=uuid.uuid4(),
            hypervisor_id=uuid.uuid4(),
            status="CREATING",
            instance_ref="vm-foreign",
            device_id=device_id,
        )
        for device_id in (uuid.uuid4(), None)
    ]
    async with sessions() as db:
        db.add_all(foreign)
        await db.commit()
    before = await _others(sessions, [])

    def make() -> Lab:
        labs.append(Lab(sessions))
        return labs[-1]

    try:
        yield make
    finally:
        own = [uuid.UUID(lab.request_id) for lab in labs]
        after = await _others(sessions, own)
        reservations = [uuid.UUID(lab.reservation_id) for lab in labs]
        async with sessions() as db:
            ours = [*own, *(row.request_id for row in foreign)]
            await db.execute(delete(DynamicInstance).where(DynamicInstance.request_id.in_(ours)))
            await db.execute(
                delete(ExecutionRun).where(ExecutionRun.reservation_id.in_(reservations))
            )
            await db.commit()
    assert after == before


async def test_a_create_that_finishes_while_its_device_is_asked_for_is_torn_down(new_lab):
    lab = new_lab()
    asked, finished = asyncio.Event(), asyncio.Event()
    teardown: list[asyncio.Task] = []
    serve = lab.inventory.handle

    def handle(request):
        if request.url.path.endswith("/close"):
            asked.set()
        return serve(request)

    async def pause():
        if asked.is_set():
            await finished.wait()

    async def begin_teardown():
        teardown.append(asyncio.create_task(lab.end()))
        await asked.wait()

    lab.inventory.handle, lab.pause = handle, pause
    lab.at["device stored, answer on its way"] = [begin_teardown]
    with handling(lab):
        assert await lab.deliver("provision_requested") == "ack"
        assert (await lab.row()).status == "ACTIVE"
        finished.set()
        await teardown[0]
    await lab.assert_nothing_is_left()


async def test_a_row_retired_before_its_device_is_named_undoes_the_create(new_lab):
    lab = new_lab()
    with handling(lab):
        lab.at["device stored, answer on its way"] = [lab.end]
        assert await lab.deliver("provision_requested") == "ack"
    await lab.assert_nothing_is_left()


async def test_creates_and_teardowns_that_meet_at_random_leave_nothing(new_lab):
    rng = random.Random(2674)

    async def one_round(number: int) -> str:
        lab = new_lab()

        async def pause():
            await asyncio.sleep(rng.uniform(0, 0.004))

        lab.pause = pause
        if number % 3 == 0:
            lab.stop(rng.choice(STEPS[STEPS.index("device asked for") :]), Killed)
        with handling(lab):
            await asyncio.gather(lab.deliver("provision_requested"), _end_after(lab, rng))
        row = await lab.row()
        if row is not None and row.status == "CREATING" and row.instance_ref is None:
            # The teardown listed the rows before this one was there, and the create then
            # read that the reservation had ended and made nothing (DYN-CREATE-3).
            assert lab.hypervisor.calls == []
            assert "create" not in lab.inventory.calls
            return "nothing begun"
        await lab.assert_nothing_is_left()
        return "destroyed"

    outcomes = [await one_round(number) for number in range(ROUNDS)]
    assert outcomes.count("destroyed") > ROUNDS / 2


async def _end_after(lab: Lab, rng: random.Random) -> None:
    await asyncio.sleep(rng.uniform(0.01, 0.12))
    await lab.end()
