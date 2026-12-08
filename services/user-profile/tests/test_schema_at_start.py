"""The user-profile service brings its schema to what it needs when it starts
(OPS-SCHEMA-2, OPS-SCHEMA-11, OPS-SCHEMA-13).

The rest of this suite builds its tables with `Base.metadata.create_all` and never runs
the app's lifespan, so none of it sees what the service does at start. Here the app's
own lifespan (`app.router.lifespan_context`, the one uvicorn runs) is entered against
a fresh in-memory SQLite database put in place of the service engine:

- on an empty database the start creates `user_preferences` and stamps the head of the
  service's own migration chain, `services/user-profile/migrations`, read here from
  that directory;
- on a database stamped at a revision the chain does not hold, with
  `DB_MIGRATE_ON_START` on (the default), the start is refused with the line that
  names the service, the stamp, and the head; with it off, the service starts and the
  database is left as it was.

SQLite takes no advisory lock (OPS-SCHEMA-12) and has no schemas, so the suite's empty
`DB_SCHEMA` is the default schema here. Not seen: an upgrade of a schema stamped behind
the head (it runs the chain's `env.py`, which reads `DATABASE_URL`), which
`services/common/tests/test_schema_upgrade_on_start.py` covers with a chain of its own.
"""

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from app import main as app_main
from app.config import settings
from app.main import app
from herd_common.schema_init import SchemaStartRefused
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
UNKNOWN_STAMP = "9999_from_a_newer_build"


def _chain_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


@pytest.fixture
async def database(monkeypatch):
    """A fresh in-memory database in place of the service engine the lifespan uses."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(app_main, "engine", engine)
    yield engine
    await engine.dispose()


async def _tables(engine) -> set[str]:
    async with engine.connect() as conn:
        return set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))


async def _stamps(engine) -> list[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT version_num FROM alembic_version"))
        return [row[0] for row in rows]


async def _stamped_by_a_newer_build(engine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(app_main.Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        await conn.execute(text(f"INSERT INTO alembic_version VALUES ('{UNKNOWN_STAMP}')"))


async def test_a_start_on_an_empty_database_creates_the_table_and_stamps_the_chain_head(
    database,
):
    assert await _tables(database) == set()
    async with app.router.lifespan_context(app):
        assert await _tables(database) == {"user_preferences", "alembic_version"}
        assert await _stamps(database) == [_chain_head()]


async def test_a_start_on_a_schema_a_newer_build_stamped_is_refused_naming_the_service(
    database, monkeypatch
):
    monkeypatch.setattr(settings, "db_migrate_on_start", True)
    await _stamped_by_a_newer_build(database)
    with pytest.raises(SchemaStartRefused) as refused:
        async with app.router.lifespan_context(app):
            pytest.fail("the service started on a schema a newer build migrated")
    assert str(refused.value) == (
        f"Service 'user-profile': schema 'None' is stamped at revision {UNKNOWN_STAMP}, "
        f"which is not in this build's migration chain (head {_chain_head()}): a newer "
        "build migrated it. The service does not start on it and migrates nothing down. "
        "Start the newer build, downgrade the schema with it, or set "
        "DB_MIGRATE_ON_START=false to start on it anyway (docs/OPERATIONS.md, Upgrade path)."
    )
    assert await _stamps(database) == [UNKNOWN_STAMP]


async def test_with_migrate_on_start_off_the_service_starts_on_that_schema_and_leaves_it(
    database, monkeypatch
):
    monkeypatch.setattr(settings, "db_migrate_on_start", False)
    await _stamped_by_a_newer_build(database)
    async with app.router.lifespan_context(app):
        assert await _stamps(database) == [UNKNOWN_STAMP]
        assert await _tables(database) == {"user_preferences", "alembic_version"}
