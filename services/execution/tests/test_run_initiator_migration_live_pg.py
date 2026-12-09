"""Postgres-live proof of migration 0027, which records what started each execution run
(issue #1937, CFG-RUN-10).

In a scratch schema of its own, created and committed for the test and dropped after,
whose `execution_runs` table is built from the model and cut back to the 0026 shape
(no `initiator`, no `retried_by`, no `ck_execution_runs_initiator`), filled with rows
of every shape the backfill tells apart and every shape it cannot:

- the upgrade gives each row the initiator its shape proves: the nil user with no
  reservation `health_poll`, the nil user with a reservation `wiring`, a dedupe key
  `dynamic_instance`, and every other row `unknown` (a manual execute with and
  without a reservation, a scheduled apply, a retry, a device check, a dynamic-instance
  teardown step); `retried_by` is NULL on every row and no other column changes;
- after it the column is NOT NULL with no default and holds only the nine values: an
  INSERT that names none, and one that names another value, are refused with the
  not-null and check violations (SQLSTATE 23502, 23514), and each of the nine is taken;
- the downgrade drops both columns and the constraint and leaves every other column of
  every row as it was; a second upgrade gives every row the same values again.

Used ledger (issue #819, docs/specs/TESTING.md): in the gate this suite runs against
the gate's already-used execution schema. It writes nothing there (its only statements
there are the scratch schema's CREATE and DROP and the schema check).

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import asyncpg
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.execution_run import ExecutionRun
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

EXECUTION_SCHEMA = "execution"

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0027_execution_run_initiator.py"
)
_spec = importlib.util.spec_from_file_location("execution_run_initiator", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

NIL = uuid.UUID(int=0)
OWNER = uuid.uuid4()
RES = uuid.uuid4()
HYPERVISOR = uuid.uuid4()

# (label, user_id, reservation_id, dedupe_key, action, the initiator the backfill gives)
SEEDED = [
    ("health poll login", NIL, None, None, "login", "health_poll"),
    ("health poll status", NIL, None, None, "status", "health_poll"),
    ("wiring connect", NIL, RES, None, "connect_ports", "wiring"),
    ("wiring vlan", NIL, RES, None, "create_vlan", "wiring"),
    ("dynamic create", OWNER, RES, "stream:41", "create_instance", "dynamic_instance"),
    ("dynamic create login", OWNER, RES, "stream:41", "login", "dynamic_instance"),
    ("dynamic teardown", OWNER, RES, None, "destroy_instance", "unknown"),
    ("manual execute", OWNER, None, None, "status", "unknown"),
    ("manual execute on a reservation", OWNER, RES, None, "configure", "unknown"),
    ("scheduled apply", OWNER, RES, None, "configure", "unknown"),
    ("device check", uuid.uuid4(), None, None, "status", "unknown"),
]

_OTHER_COLUMNS = (
    "id, device_id, driver_id, driver_sha256, action, status, reservation_id, user_id, "
    "input_params::text, output, error, port_a, port_b, dedupe_key, started_at, "
    "completed_at, duration_ms, created_at"
)


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _engine(schema: str):
    return create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": "5s"}},
    )


def _run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


async def _other_columns(engine) -> list[tuple]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(f"SELECT {_OTHER_COLUMNS} FROM execution_runs ORDER BY id")
        )
        return [tuple(r) for r in result.all()]


async def _initiators(engine) -> dict[uuid.UUID, tuple]:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT id, initiator, retried_by FROM execution_runs"))
        return {r[0]: (r[1], r[2]) for r in result.all()}


async def _columns(engine, schema: str) -> dict[str, tuple]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema = :s AND table_name = 'execution_runs'"
            ),
            {"s": schema},
        )
        return {r[0]: (r[1], r[2]) for r in result.all()}


async def _constraints(engine, schema: str) -> set[str]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
                "WHERE n.nspname = :s AND c.contype = 'c'"
            ),
            {"s": schema},
        )
        return {r[0] for r in result.all()}


def _sqlstate(exc: IntegrityError) -> str | None:
    cause = exc.orig.__cause__ if exc.orig is not None else None
    return getattr(cause, "sqlstate", None) if isinstance(cause, asyncpg.PostgresError) else None


async def _insert(engine, initiator_clause: str, params: dict) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO execution_runs (id, device_id, driver_id, driver_sha256, action, "
                f"status, user_id, input_params{initiator_clause[0]}) VALUES (:id, :d, :d, 'sha', "
                f"'status', 'PENDING', :d, '{{}}'{initiator_clause[1]})"
            ),
            {"id": uuid.uuid4(), "d": uuid.uuid4(), **params},
        )


async def test_migration_0027_backfills_every_shape_and_round_trips():
    scratch = f"execution_runs_0027_{uuid.uuid4().hex[:12]}"
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
    engine = _engine(scratch)
    try:
        await assert_connected_schema(engine, scratch)
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: ExecutionRun.metadata.create_all(c, tables=[ExecutionRun.__table__])
            )
            # Back to the 0026 shape.
            await conn.execute(
                text("ALTER TABLE execution_runs DROP CONSTRAINT ck_execution_runs_initiator")
            )
            await conn.execute(text("ALTER TABLE execution_runs DROP COLUMN initiator"))
            await conn.execute(text("ALTER TABLE execution_runs DROP COLUMN retried_by"))

        expected: dict[uuid.UUID, str] = {}
        async with engine.begin() as conn:
            for i, (_label, user, res, dedupe, action, initiator) in enumerate(SEEDED):
                run_id = uuid.uuid4()
                expected[run_id] = initiator
                await conn.execute(
                    text(
                        "INSERT INTO execution_runs (id, device_id, driver_id, driver_sha256, "
                        "action, status, reservation_id, user_id, input_params, output, error, "
                        "port_a, port_b, dedupe_key, duration_ms) VALUES (:id, :dev, :drv, 'sha', "
                        ":action, :status, :res, :user, :params, :out, :err, :pa, :pb, :dk, :ms)"
                    ),
                    {
                        "id": run_id,
                        "dev": HYPERVISOR
                        if dedupe or action == "destroy_instance"
                        else uuid.uuid4(),
                        "drv": uuid.uuid4(),
                        "action": action,
                        "status": "FAILED" if i % 2 else "SUCCESS",
                        "res": res,
                        "user": user,
                        "params": f'{{"dry_run": false, "n": {i}}}',
                        "out": None if i % 3 else f"out {i}",
                        "err": f"err {i}" if i % 2 else None,
                        "pa": f"Ethernet{i}" if res else None,
                        "pb": None,
                        "dk": dedupe,
                        "ms": i,
                    },
                )
        before = await _other_columns(engine)
        assert len(before) == len(SEEDED)

        assert _migration._schema is None
        async with engine.begin() as conn:
            await conn.run_sync(_run, _migration.upgrade)
        assert await _initiators(engine) == {k: (v, None) for k, v in expected.items()}
        assert await _other_columns(engine) == before
        columns = await _columns(engine, scratch)
        assert columns["initiator"] == ("NO", None)
        assert columns["retried_by"] == ("YES", None)
        assert "ck_execution_runs_initiator" in await _constraints(engine, scratch)

        # The column refuses a row that names no initiator and one that names another.
        with pytest.raises(IntegrityError) as missing:
            await _insert(engine, ("", ""), {})
        assert _sqlstate(missing.value) == "23502"
        with pytest.raises(IntegrityError) as other:
            await _insert(engine, (", initiator", ", :v"), {"v": "operator"})
        assert _sqlstate(other.value) == "23514"
        for value in _migration.INITIATORS:
            await _insert(engine, (", initiator", ", :v"), {"v": value})
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM execution_runs WHERE id <> ALL(:ids)"),
                {"ids": list(expected)},
            )
        assert await _other_columns(engine) == before

        async with engine.begin() as conn:
            await conn.run_sync(_run, _migration.downgrade)
        columns = await _columns(engine, scratch)
        assert "initiator" not in columns and "retried_by" not in columns
        assert "ck_execution_runs_initiator" not in await _constraints(engine, scratch)
        assert await _other_columns(engine) == before

        async with engine.begin() as conn:
            await conn.run_sync(_run, _migration.upgrade)
        assert await _initiators(engine) == {k: (v, None) for k, v in expected.items()}
        assert await _other_columns(engine) == before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{scratch}" CASCADE'))
        async with execution.connect() as conn:
            exists = (
                await conn.execute(
                    text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"),
                    {"s": scratch},
                )
            ).scalar_one()
        await execution.dispose()
    assert exists == 0
