"""A reservations ledger of a test's own on a real Postgres (issue #2245).

A live suite that commits reservations or outbox events commits them here and not in the
`reservations` schema: the gate runs these suites on the database of its own running
stack, whose sweep, classifier, and relay select from that schema whoever wrote the row.
The schema is `herd_common.pg_live_suite.scratch_schema`'s, so it is dropped after the
test and, when the run is killed, stays behind where no service reads it.

A used ledger holds other people's rows (issue #819), so each ledger starts with some:
strangers' reservations in every status, with devices, a dynamic request each, and an
unpublished event each. `scratch_ledger` compares them whole after the test.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from app.database import Base
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    ENDED_STATUSES,
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from herd_common.pg_live_suite import assert_connected_schema, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

_STRANGERS_ROWS = {
    "bookings": "SELECT t.id::text, t::text FROM reservations t WHERE t.id = ANY(:ids)",
    "devices": (
        "SELECT t.device_id::text, t::text FROM reservation_devices t "
        "WHERE t.reservation_id = ANY(:ids)"
    ),
    "dynamic requests": (
        "SELECT t.id::text, t::text FROM reservation_dynamic_requests t "
        "WHERE t.reservation_id = ANY(:ids)"
    ),
    "events": (
        "SELECT t.id::text, t::text FROM outbox t "
        "WHERE t.payload->>'reservation_id' = ANY(CAST(CAST(:ids AS uuid[]) AS text[]))"
    ),
}


class ScratchLedger:
    """One scratch schema: `schema_name` is its name, `sessions` makes sessions in it, and
    `engine()` builds another engine in it, which the caller disposes."""

    def __init__(self, dsn: str, schema_name: str) -> None:
        self._dsn = dsn
        self.schema_name = schema_name
        self.default_engine = self.engine()
        # expire_on_commit=False mirrors herd_common.database.make_database.
        self.sessions = async_sessionmaker(self.default_engine, expire_on_commit=False)
        self.strangers: list[uuid.UUID] = []

    def engine(self, **server_settings: str) -> AsyncEngine:
        return create_async_engine(
            self._dsn,
            connect_args={"server_settings": {**server_settings, "search_path": self.schema_name}},
        )

    async def seed_strangers(self) -> None:
        now = datetime.now(timezone.utc)
        async with self.sessions() as s:
            for hours, status in enumerate(ReservationStatus):
                ended = status in ENDED_STATUSES
                start = now + timedelta(hours=-10 if ended else 100 + hours)
                row = Reservation(
                    id=uuid.uuid4(),
                    user_id=uuid.uuid4(),
                    device_ids=[str(uuid.uuid4()), str(uuid.uuid4())],
                    topology_type=TopologyType.PHYSICAL,
                    purpose="a stranger's booking",
                    start_time=start,
                    end_time=start + timedelta(hours=2),
                    status=status,
                )
                row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
                s.add(row)
                s.add(
                    OutboxEvent(
                        id=uuid.uuid4(),
                        subject="herd.reservations.updated",
                        payload={"reservation_id": str(row.id)},
                    )
                )
                self.strangers.append(row.id)
            await s.commit()

    async def strangers_rows(self) -> dict[str, dict[str, str]]:
        """Every column of every row that belongs to a stranger's reservation."""
        async with self.sessions() as s:
            return {
                name: {key: row for key, row in await s.execute(text(sql), {"ids": self.strangers})}
                for name, sql in _STRANGERS_ROWS.items()
            }


@asynccontextmanager
async def scratch_ledger(dsn: str, label: str) -> AsyncIterator[ScratchLedger]:
    async with scratch_schema(dsn, Base.metadata, label) as schema:
        ledger = ScratchLedger(dsn, schema)
        try:
            await assert_connected_schema(ledger.default_engine, schema)
            await ledger.seed_strangers()
            before = await ledger.strangers_rows()
            assert all(before.values()), before
            yield ledger
            assert await ledger.strangers_rows() == before
        finally:
            await ledger.default_engine.dispose()
