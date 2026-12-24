"""Postgres-live proof of migrations 0032 and 0033, which add `claimed_until` and
`failure_reported` to `device_health_status` (issues #2276 and #2329, OPS-POLL-5,
OPS-POLL-11), on a table that already holds rows.

In a scratch schema of its own, created and committed for the test and dropped after, so
no service, relay, or poller reads a row of it. Its tables are built from the models and
the health table is cut back to the 0030 shape, with a row of each kind an upgrade meets:

- the upgrade leaves both columns NULL on every existing row and changes no other
  column; a row inserted after it without naming them gets NULL and false;
- the real poll then settles each row once: a device whose failure the earlier release
  had reported gets its recovery, one that had failed fewer times gets none;
- the downgrade drops both columns and nothing else, and a second upgrade works.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import settings
from app.database import Base
from app.models.outbox import OutboxEvent
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._health_pollers import Poller

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
_VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"
OLD_COLUMNS = (
    "device_id, last_polled_at, last_status, last_run_id, consecutive_failures, "
    "next_poll_at, poll_tier, created_at, updated_at"
)
DUE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _migration(name: str):
    spec = importlib.util.spec_from_file_location(name, _VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._schema is None
    return module


CLAIMED = _migration("0032_health_row_claimed_until")
REPORTED = _migration("0033_health_row_failure_reported")


def _engine(schema: str):
    return create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": "5s"}},
    )


async def _run(engine, *steps) -> None:
    def _steps(sync_conn):
        with Operations.context(MigrationContext.configure(sync_conn)):
            for step in steps:
                step()

    async with engine.begin() as conn:
        await conn.run_sync(_steps)


async def _read(engine, columns: str) -> list[tuple]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(f"SELECT {columns} FROM device_health_status ORDER BY device_id")
        )
        return [tuple(row) for row in found]


async def _insert(engine, failures: int, status: str) -> uuid.UUID:
    device_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO device_health_status "
                "(device_id, last_status, consecutive_failures, next_poll_at) "
                "VALUES (:d, :s, :f, :at)"
            ),
            {"d": device_id, "s": status, "f": failures, "at": DUE},
        )
    return device_id


async def test_the_upgrade_keeps_what_was_reported_and_round_trips(monkeypatch):
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 3)
    monkeypatch.setattr(settings, "health_poll_notify_enabled", True)
    scratch = f"health_columns_{uuid.uuid4().hex[:12]}"
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
    engine = _engine(scratch)
    try:
        await assert_connected_schema(engine, scratch)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _run(engine, REPORTED.downgrade, CLAIMED.downgrade)
        never = await _insert(engine, 0, "UNKNOWN")
        healthy = await _insert(engine, 0, "HEALTHY")
        short = await _insert(engine, 2, "UNREACHABLE")
        reported = await _insert(engine, 5, "UNREACHABLE")
        before = await _read(engine, OLD_COLUMNS)

        await _run(engine, CLAIMED.upgrade, REPORTED.upgrade)
        assert await _read(engine, OLD_COLUMNS) == before
        assert await _read(engine, "claimed_until, failure_reported") == [(None, None)] * 4
        added = await _insert(engine, 0, "UNKNOWN")
        claims = dict(await _read(engine, "device_id, claimed_until"))
        assert set(claims.values()) == {None}
        flags = dict(await _read(engine, "device_id, failure_reported"))
        assert flags == {added: False, never: None, healthy: None, short: None, reported: None}

        sf = async_sessionmaker(engine, expire_on_commit=False)
        poller = Poller(sf, [])
        for device_id in (never, healthy, short, reported, added):
            await poller.module.fire_poll(sf, device_id, 60)
        async with sf() as db:
            events = (await db.execute(select(OutboxEvent))).scalars().all()
        assert [(e.payload["device_id"], e.payload["transition_kind"]) for e in events] == [
            (str(reported), "recovery")
        ]
        assert {flag for _, flag in await _read(engine, "device_id, failure_reported")} == {False}

        after = await _read(engine, OLD_COLUMNS)
        await _run(engine, REPORTED.downgrade, CLAIMED.downgrade)
        assert await _read(engine, OLD_COLUMNS) == after
        assert len((await _read(engine, "*"))[0]) == len(OLD_COLUMNS.split(","))
        await _run(engine, CLAIMED.upgrade, REPORTED.upgrade)
        assert await _read(engine, "claimed_until, failure_reported") == [(None, None)] * 5
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{scratch}" CASCADE'))
        await execution.dispose()
