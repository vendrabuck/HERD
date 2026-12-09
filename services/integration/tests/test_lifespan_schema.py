"""The service's own lifespan brings its schema up before it serves (INTEG-CONSUME-4,
OPS-SCHEMA-2, OPS-SCHEMA-8, OPS-SCHEMA-13).

Each test enters the lifespan the app REGISTERED (`app.router.lifespan_context`), not
the module function, against a real file-backed SQLite database in place of the
service's engine, with the real `create_all_and_stamp` and the real consumer schema
gate. Only the NATS consumer's start and stop are replaced by recorders, since no
NATS server runs here.

- a fresh database gets both webhook tables and is stamped at the head of the
  service's own migration chain, and the consumer starts once;
- a database stamped at a revision the chain does not hold refuses the start, with
  the line naming the service, and the consumer never starts;
- a database stamped at the head but missing a model table defers the consumer, and
  shutdown ends that pending gate without ever starting it.

`migrate=settings.db_migrate_on_start` and `service="integration"` are also pinned
statically for every service by `tests/unit/test_schema_upgrade_wiring.py`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from app import main as main_module
from herd_common.schema_init import SchemaStartRefused
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
_TABLES = {"webhook_subscriptions", "webhook_deliveries"}


def _chain_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(_MIGRATIONS))
    return ScriptDirectory.from_config(config).get_current_head()


@pytest.fixture
async def engine(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/schema.db", poolclass=NullPool)
    monkeypatch.setattr(main_module, "engine", engine)
    yield engine
    await engine.dispose()


@pytest.fixture
def consumer(monkeypatch) -> list[str]:
    """What the service did with its NATS consumer, in order."""
    events: list[str] = []

    async def _start(app) -> bool:
        events.append("started")
        return True

    async def _stop(app) -> None:
        events.append("stopped")

    monkeypatch.setattr(main_module, "start_nats_consumer", _start)
    monkeypatch.setattr(main_module, "stop_nats_consumer", _stop)
    return events


async def _state(engine) -> tuple[set[str], list[str]]:
    def _read(conn):
        tables = set(inspect(conn).get_table_names())
        stamps = []
        if "alembic_version" in tables:
            stamps = [
                row[0] for row in conn.execute(text("SELECT version_num FROM alembic_version"))
            ]
        return tables, stamps

    async with engine.connect() as conn:
        return await conn.run_sync(_read)


async def _stamp(engine, revision: str, tables: set[str]) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: main_module.Base.metadata.create_all(
                sync, tables=[main_module.Base.metadata.tables[name] for name in tables]
            )
        )
        await conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        await conn.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})


async def test_a_fresh_database_gets_the_tables_and_the_chain_head_before_the_consumer(
    engine, consumer
):
    app = main_module.app
    async with app.router.lifespan_context(app):
        tables, stamps = await _state(engine)
        assert _TABLES <= tables
        assert stamps == [_chain_head()]
        assert consumer == ["started"]
    assert consumer == ["started", "stopped"]


async def test_a_database_stamped_by_a_newer_build_refuses_the_start(engine, consumer):
    await _stamp(engine, "9999_from_a_newer_build", _TABLES)
    app = main_module.app

    with pytest.raises(SchemaStartRefused) as refused:
        async with app.router.lifespan_context(app):
            pytest.fail("the service must not serve on this schema")

    assert str(refused.value).startswith(
        "Service 'integration': schema 'None' is stamped at revision "
        f"9999_from_a_newer_build, which is not in this build's migration chain "
        f"(head {_chain_head()})"
    )
    assert consumer == []
    assert await _state(engine) == (_TABLES | {"alembic_version"}, ["9999_from_a_newer_build"])


async def test_a_pending_consumer_gate_is_ended_at_shutdown_without_starting_it(engine, consumer):
    await _stamp(engine, _chain_head(), {"webhook_subscriptions"})
    app = main_module.app

    async with app.router.lifespan_context(app):
        gate = app.state.consumer_schema_gate_task
        await asyncio.sleep(0)
        assert not gate.done()
        assert consumer == []
    try:
        assert gate.done()
        assert gate.cancelled()
        assert consumer == ["stopped"]
    finally:
        gate.cancel()
        app.state.consumer_schema_gate_task = None
