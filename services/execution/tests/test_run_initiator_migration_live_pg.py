"""Postgres-live proof of migration 0027, which records what started each execution run
(issue #1937, CFG-RUN-10).

In a scratch schema of its own, created and committed for the test and dropped after,
whose `execution_runs` and `dynamic_instances` tables are built from the models and
`execution_runs` cut back to the 0026 shape (no `initiator`, no `retried_by`, no
`ck_execution_runs_initiator`), filled with one ledger row (a DESTROYED dynamic
instance on one hypervisor) and a run of every historical shape the migration's
docstring names:

- the upgrade gives each row the initiator execution's tables prove and `unknown`
  where they do not: the nil user with no reservation `health_poll` (an old admin
  retry of a poll included), the nil user with a reservation `wiring` (an old retry of
  such a run included), a run on the hypervisor of a ledger row of its own
  reservation `dynamic_instance` (the create's steps with their dedupe key, the
  teardown's and the orphan destroy's without one), a run of the v0.1.0 consumer with
  a dedupe key and an action no recipe step runs `wiring`, and `unknown` for that
  consumer's `login` and `logout`, a recipe step whose ledger row is gone, a run on a
  ledger row's reservation but another device, a run on the ledger's hypervisor but
  another reservation, the consumer's runs before the dedupe key, a manual execute
  with and without a reservation, a scheduled apply, a device check, and a retry of a
  user's run; `retried_by` is NULL on every row and no other column changes;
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
from app.models.dynamic_instance import DynamicInstance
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
# RES has a dynamic instance on HYPERVISOR in the ledger; RES_V010 is a reservation of
# the dedupe-key era with none; RES_GONE had a dynamic instance whose ledger row is gone.
RES = uuid.uuid4()
RES_V010 = uuid.uuid4()
RES_GONE = uuid.uuid4()
HYPERVISOR = uuid.uuid4()
SWITCH = uuid.uuid4()
DEVICE = uuid.uuid4()
KEY = "reservations:41"

# The writer each row stands for, and the run's (user_id, reservation_id, dedupe_key,
# action, device_id), then the initiator the backfill gives. Every historical shape
# the migration docstring names is here.
SEEDED = [
    # The health poll, since the first public commit.
    ("health poll login", NIL, None, None, "login", DEVICE, "health_poll"),
    ("health poll status", NIL, None, None, "status", DEVICE, "health_poll"),
    # An admin's retry of a failed poll kept the nil user and no reservation: read as
    # its original (the lead's decision, recorded in the migration docstring).
    ("retry of a failed poll", NIL, None, None, "status", DEVICE, "health_poll"),
    # The wiring consumer under the nil user, since #368.
    ("wiring connect", NIL, RES_V010, None, "connect_ports", SWITCH, "wiring"),
    ("wiring vlan", NIL, RES, None, "create_vlan", SWITCH, "wiring"),
    ("retry of a failed wiring run", NIL, RES, None, "add_to_vlan", SWITCH, "wiring"),
    # A dynamic-instance create (dedupe key), teardown, and orphan destroy (none), each
    # on the hypervisor of RES's ledger row.
    ("dynamic create login", OWNER, RES, KEY, "login", HYPERVISOR, "dynamic_instance"),
    ("dynamic create", OWNER, RES, KEY, "create_instance", HYPERVISOR, "dynamic_instance"),
    ("dynamic create logout", OWNER, RES, KEY, "logout", HYPERVISOR, "dynamic_instance"),
    ("dynamic teardown login", OWNER, RES, None, "login", HYPERVISOR, "dynamic_instance"),
    (
        "dynamic teardown destroy",
        OWNER,
        RES,
        None,
        "destroy_instance",
        HYPERVISOR,
        "dynamic_instance",
    ),
    ("orphan destroy logout", OWNER, RES, None, "logout", HYPERVISOR, "dynamic_instance"),
    # The consumer's provisioning runs from #190 to #447 (v0.1.0): the owner, the
    # reservation, the event's dedupe key, on a switch.
    ("v0.1.0 L1 connect", OWNER, RES_V010, KEY, "connect_ports", SWITCH, "wiring"),
    ("v0.1.0 L1 disconnect", OWNER, RES_V010, KEY, "disconnect_ports", SWITCH, "wiring"),
    ("v0.1.0 L2 create vlan", OWNER, RES_V010, KEY, "create_vlan", SWITCH, "wiring"),
    ("v0.1.0 L2 add to vlan", OWNER, RES_V010, KEY, "add_to_vlan", SWITCH, "wiring"),
    ("v0.1.0 L2 remove", OWNER, RES_V010, KEY, "remove_from_vlan", SWITCH, "wiring"),
    ("v0.1.0 L2 delete vlan", OWNER, RES_V010, KEY, "delete_vlan", SWITCH, "wiring"),
    ("v0.1.0 L3 route", OWNER, RES_V010, KEY, "configure_route", SWITCH, "wiring"),
    ("v0.1.0 L3 route removal", OWNER, RES_V010, KEY, "remove_route", SWITCH, "wiring"),
    # Its sessions' login and logout look like a recipe step whose ledger row is gone.
    ("v0.1.0 L3 login", OWNER, RES_V010, KEY, "login", SWITCH, "unknown"),
    ("v0.1.0 L2 logout", OWNER, RES_V010, KEY, "logout", SWITCH, "unknown"),
    # A recipe step whose ledger row is gone (deleted by hand).
    ("create login, row gone", OWNER, RES_GONE, KEY, "login", HYPERVISOR, "unknown"),
    ("create, row gone", OWNER, RES_GONE, KEY, "create_instance", HYPERVISOR, "unknown"),
    ("teardown, row gone", OWNER, RES_GONE, None, "destroy_instance", HYPERVISOR, "unknown"),
    # The same reservation as a ledger row on another device, and the same hypervisor
    # on another reservation, match no row.
    ("manual execute on RES", OWNER, RES, None, "configure", SWITCH, "unknown"),
    ("scheduled apply on RES", OWNER, RES, None, "configure", DEVICE, "unknown"),
    # The consumer's runs before #190: no dedupe key.
    ("pre-#190 L1 connect", OWNER, RES_V010, None, "connect_ports", SWITCH, "unknown"),
    ("manual execute", OWNER, None, None, "status", DEVICE, "unknown"),
    ("manual execute on a reservation", OWNER, RES_V010, None, "configure", DEVICE, "unknown"),
    ("device check", uuid.uuid4(), None, None, "status", DEVICE, "unknown"),
    ("retry of a user run", OWNER, None, None, "status", DEVICE, "unknown"),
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


def _wanted(expected: dict[uuid.UUID, tuple[str, str]]) -> dict[str, tuple]:
    return {label: (initiator, None) for label, initiator in expected.values()}


async def _labelled(engine, expected: dict[uuid.UUID, tuple[str, str]]) -> dict[str, tuple]:
    """Each seeded row's (initiator, retried_by), keyed by its label."""
    stored = await _initiators(engine)
    assert set(stored) == set(expected)
    return {expected[run_id][0]: value for run_id, value in stored.items()}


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
                lambda c: ExecutionRun.metadata.create_all(
                    c, tables=[ExecutionRun.__table__, DynamicInstance.__table__]
                )
            )
            # Back to the 0026 shape.
            await conn.execute(
                text("ALTER TABLE execution_runs DROP CONSTRAINT ck_execution_runs_initiator")
            )
            await conn.execute(text("ALTER TABLE execution_runs DROP COLUMN initiator"))
            await conn.execute(text("ALTER TABLE execution_runs DROP COLUMN retried_by"))

        # RES's dynamic instance, retired as every finished one is (rows are kept).
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO dynamic_instances (id, request_id, reservation_id, "
                    "template_id, hypervisor_id, status) VALUES (:id, :req, :res, :tpl, :hyp, "
                    "'DESTROYED')"
                ),
                {
                    "id": uuid.uuid4(),
                    "req": uuid.uuid4(),
                    "res": RES,
                    "tpl": uuid.uuid4(),
                    "hyp": HYPERVISOR,
                },
            )

        expected: dict[uuid.UUID, tuple[str, str]] = {}
        async with engine.begin() as conn:
            for i, (label, user, res, dedupe, action, device, initiator) in enumerate(SEEDED):
                run_id = uuid.uuid4()
                expected[run_id] = (label, initiator)
                await conn.execute(
                    text(
                        "INSERT INTO execution_runs (id, device_id, driver_id, driver_sha256, "
                        "action, status, reservation_id, user_id, input_params, output, error, "
                        "port_a, port_b, dedupe_key, duration_ms) VALUES (:id, :dev, :drv, 'sha', "
                        ":action, :status, :res, :user, :params, :out, :err, :pa, :pb, :dk, :ms)"
                    ),
                    {
                        "id": run_id,
                        "dev": device,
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
        assert await _labelled(engine, expected) == _wanted(expected)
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
        assert await _labelled(engine, expected) == _wanted(expected)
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
