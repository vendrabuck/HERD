"""Two parties on two connections of one PostgreSQL schema, one held at its commit until the
other is seen waiting for its locks, and the rows of another reservation beside them. Shared
by the live suites of a join's start (test_a_join_is_recorded_before_it_is_driven_live_pg.py)
and of one pass at a time on a port (test_one_pass_drives_a_port_live_pg.py)."""

import asyncio
import uuid

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

WAIT_SECONDS = 30
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000


def engine_on(dsn: str, schema: str, name: str = ""):
    return create_async_engine(
        dsn,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "20s",
                "application_name": name or schema,
            }
        },
    )


async def seed_foreign(sessions) -> uuid.UUID:
    foreign = uuid.uuid4()
    async with sessions() as s:
        va = VlanAssignment(
            reservation_id=foreign,
            fabric_id=uuid.uuid4(),
            vlan_id=300,
            switch_device_ids=[],
            defined_switch_ids=[],
            created_switch_ids=[],
            status="ACTIVE",
        )
        s.add(va)
        await s.flush()
        for port, status, intended in (("9", "ACTIVE", "ACTIVE"), ("8", "FAILED", "RELEASED")):
            s.add(
                L2PortAssignment(
                    reservation_id=foreign,
                    vlan_assignment_id=va.id,
                    switch_device_id=uuid.uuid4(),
                    port=port,
                    status=status,
                    intended=intended,
                    attempts=ABOVE_THE_CAP,
                )
            )
        await s.commit()
    return foreign


async def rows_of_reservation(sessions, reservation) -> list[tuple]:
    out: list[tuple] = []
    async with sessions() as s:
        for model in (L2PortAssignment, VlanAssignment):
            rows = await s.execute(
                select(*model.__table__.c)
                .where(model.reservation_id == uuid.UUID(str(reservation)))
                .order_by(model.id)
            )
            out.extend(tuple(map(str, row)) for row in rows)
    return out


class Gate:
    """Stops the first commit of a gated session after its writes were sent, its locks held."""

    def __init__(self) -> None:
        self.inside, self.proceed = asyncio.Event(), asyncio.Event()

    def sessions(self, engine):
        gate = self

        class Gated(AsyncSession):
            async def commit(self):
                if not gate.inside.is_set():
                    await self.flush()
                    gate.inside.set()
                    await asyncio.wait_for(gate.proceed.wait(), WAIT_SECONDS)
                await super().commit()

        return async_sessionmaker(engine, class_=Gated, expire_on_commit=False)


async def one_after_the_other(dsn, sessions, schema, first, second) -> tuple:
    """`first(session)` is held at its commit until `second(session)`, on an engine of its
    own, is seen waiting on a lock; the answers of both."""
    gate, waits_as = Gate(), f"w{schema[-12:]}"
    holder, waiter = engine_on(dsn, schema, "holder"), engine_on(dsn, schema, waits_as)
    try:
        waiting = async_sessionmaker(waiter, expire_on_commit=False)  # as the service makes them
        async with gate.sessions(holder)() as h, waiting() as w:
            one = asyncio.create_task(first(h))
            await asyncio.wait_for(gate.inside.wait(), WAIT_SECONDS)
            two = asyncio.create_task(second(w))
            async with asyncio.timeout(WAIT_SECONDS):
                while True:
                    async with sessions() as s:
                        waits = await s.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE application_name = :app AND wait_event_type = 'Lock'"
                            ),
                            {"app": waits_as},
                        )
                    if waits:
                        break
                    assert not two.done(), "the second party did not wait"
                    await asyncio.sleep(0.02)
            gate.proceed.set()
            return await asyncio.wait_for(asyncio.gather(one, two), WAIT_SECONDS)
    finally:
        gate.proceed.set()
        await holder.dispose()
        await waiter.dispose()
