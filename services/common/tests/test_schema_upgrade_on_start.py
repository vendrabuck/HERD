"""Upgrade at start (issue #1349): `create_all_and_stamp(..., migrate=True)`.

The decision table (`decide_start_step`) is enumerated over every input it reads. The
end-to-end tests run the real helper against a file-backed SQLite database and a real
on-disk Alembic chain whose `env.py` reads the database URL from the environment, so
`alembic upgrade head` really runs, in the helper's worker thread, the way a service's
own env.py runs under `make migrate`. SQLite takes no advisory lock; the lock, two
concurrent starts, a used schema of two real service chains, and a failed multi-revision
upgrade on Postgres are in `test_schema_upgrade_on_start_live_pg.py`.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import traceback

import pytest
from alembic import command
from alembic.config import Config
from herd_common import schema_init
from herd_common.schema_init import (
    SchemaInitResult,
    SchemaStartRefused,
    SchemaStartStep,
    alembic_config_value,
    create_all_and_stamp,
    decide_start_step,
    schema_upgrade_lock_key,
)
from sqlalchemy import Column, Integer, MetaData, String, Table, event, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

URL_VARIABLE = "HERD_SCHEMA_UPGRADE_TEST_URL"
FIRST, SECOND = "0001", "0002"

# Reads the URL the test names; one transaction for the whole upgrade, as every
# service's env.py runs it.
_ENV_PY = f"""
import os
from alembic import context
from sqlalchemy import create_engine, pool

engine = create_engine(os.environ["{URL_VARIABLE}"], poolclass=pool.NullPool)
with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
"""

# An env.py that runs nothing: the upgrade "succeeds" and the stamp does not move.
_IDLE_ENV_PY = "pass\n"

# An env.py whose upgrade succeeds and then leaves a version table with no
# `version_num` column, so the read of the stamp afterwards raises.
_UNREADABLE_STAMP_ENV_PY = _ENV_PY.replace(
    "engine.dispose()",
    """with engine.begin() as connection:
    connection.exec_driver_sql("DROP TABLE alembic_version")
    connection.exec_driver_sql("CREATE TABLE alembic_version (moved_elsewhere VARCHAR)")
engine.dispose()""",
)

_FIRST_FILE = f"""
import sqlalchemy as sa
from alembic import op
revision = "{FIRST}"
down_revision = None
branch_labels = None
depends_on = None
def upgrade():
    op.create_table("widget", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("name", sa.String))
def downgrade():
    op.drop_table("widget")
"""

_SECOND_FILE = f"""
import sqlalchemy as sa
from alembic import op
revision = "{SECOND}"
down_revision = "{FIRST}"
branch_labels = None
depends_on = None
def upgrade():
    op.create_table("gadget", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("label", sa.String))
def downgrade():
    op.drop_table("gadget")
"""

# A revision whose statement the database refuses, with text a log must not carry.
_FAILING_SECOND_FILE = f"""
from alembic import op
revision = "{SECOND}"
down_revision = "{FIRST}"
branch_labels = None
depends_on = None
def upgrade():
    op.execute("SELECT secret_marker_column FROM no_such_table_for_issue_1349")
def downgrade():
    pass
"""


# -- The decision table ---------------------------------------------------------

HEAD = "0009"
BEHIND = "0003"
NEWER = "0010_from_a_newer_build"
CHAIN = frozenset({"0001", BEHIND, HEAD})

# (had_tables, stamp, readable chain, migrate) to the step. ANY in a key position
# means "every value": the row holds whatever that input is.
ANY = object()
_TABLE = [
    # Unstamped schemas: the #419 paths, whatever the chain or the setting says.
    ((False, None, ANY, ANY), SchemaStartStep.CREATE_AND_STAMP),
    ((True, None, ANY, ANY), SchemaStartStep.CREATE_LEGACY),
    # migrate off: a stamped schema is never changed and never refused.
    ((ANY, HEAD, ANY, False), SchemaStartStep.NO_CHANGE),
    ((ANY, BEHIND, ANY, False), SchemaStartStep.NO_CHANGE),
    ((ANY, NEWER, ANY, False), SchemaStartStep.NO_CHANGE),
    # A stamp with no model table: only reported, whatever the stamp.
    ((False, HEAD, ANY, True), SchemaStartStep.NO_CHANGE),
    ((False, BEHIND, ANY, True), SchemaStartStep.NO_CHANGE),
    ((False, NEWER, ANY, True), SchemaStartStep.NO_CHANGE),
    # migrate on, tables present.
    ((True, HEAD, True, True), SchemaStartStep.NO_CHANGE),
    ((True, BEHIND, True, True), SchemaStartStep.UPGRADE),
    ((True, NEWER, True, True), SchemaStartStep.REFUSE_NEWER),
    ((True, HEAD, False, True), SchemaStartStep.REFUSE_UNREADABLE_CHAIN),
    ((True, BEHIND, False, True), SchemaStartStep.REFUSE_UNREADABLE_CHAIN),
    ((True, NEWER, False, True), SchemaStartStep.REFUSE_UNREADABLE_CHAIN),
]


def _expected(had_tables, stamp, readable, migrate):
    found = [
        step
        for key, step in _TABLE
        if all(k is ANY or k == v for k, v in zip(key, (had_tables, stamp, readable, migrate)))
    ]
    assert len(found) == 1, f"the table covers {(had_tables, stamp, readable, migrate)} {found}"
    return found[0]


@pytest.mark.parametrize(
    ("had_tables", "stamp", "readable", "migrate"),
    list(
        itertools.product((False, True), (None, HEAD, BEHIND, NEWER), (True, False), (False, True))
    ),
)
def test_decide_start_step_covers_every_input(had_tables, stamp, readable, migrate):
    step = decide_start_step(
        had_tables=had_tables,
        stamp=stamp,
        chain_head=HEAD if readable else None,
        chain_revisions=CHAIN if readable else None,
        migrate=migrate,
    )
    assert step is _expected(had_tables, stamp, readable, migrate)


def test_only_the_create_and_upgrade_steps_write():
    assert {step for step in SchemaStartStep if step.writes} == {
        SchemaStartStep.CREATE_AND_STAMP,
        SchemaStartStep.CREATE_LEGACY,
        SchemaStartStep.UPGRADE,
    }


def test_the_lock_key_is_one_per_schema_and_its_text_is_fixed():
    # hashtext() hashes this text server-side: an old and a new build must agree on it.
    assert schema_upgrade_lock_key("acl") == "herd-schema-upgrade:acl"
    assert schema_upgrade_lock_key("user_profile") != schema_upgrade_lock_key("acl")
    assert schema_upgrade_lock_key(None) == "herd-schema-upgrade:"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://herd:plain@postgres:5432/herd",
        "postgresql+asyncpg://h%65rd:pa%25ss%40word@postgres:5432/herd",
        "postgresql+asyncpg://herd:100%%@postgres:5432/herd",
    ],
)
def test_alembic_config_value_round_trips_a_url_through_alembic_config(url):
    config = Config()
    config.set_main_option("sqlalchemy.url", alembic_config_value(url))
    assert config.get_section(config.config_ini_section)["sqlalchemy.url"] == url
    assert config.get_main_option("sqlalchemy.url") == url


# -- End to end on SQLite ---------------------------------------------------------


@pytest.fixture
def chain(tmp_path):
    """A one-revision chain; `add(text)` ships a second revision, `env(text)` an env.py."""
    location = tmp_path / "migrations"
    (location / "versions").mkdir(parents=True)
    (location / "versions" / f"{FIRST}.py").write_text(_FIRST_FILE)
    (location / "env.py").write_text(_ENV_PY)

    class _Chain:
        path = location

        @staticmethod
        def add(source: str) -> None:
            (location / "versions" / f"{SECOND}.py").write_text(source)

        @staticmethod
        def env(source: str) -> None:
            (location / "env.py").write_text(source)

    return _Chain


@pytest.fixture
async def database(tmp_path, monkeypatch):
    """A file-backed SQLite database migrated to FIRST, with two used rows."""
    path = tmp_path / "upgrade.sqlite"
    monkeypatch.setenv(URL_VARIABLE, f"sqlite:///{path}")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    yield engine
    await engine.dispose()


def _widget_only():
    metadata = MetaData()
    Table("widget", metadata, Column("id", Integer, primary_key=True), Column("name", String))
    return metadata


def _widget_and_gadget():
    metadata = _widget_only()
    Table("gadget", metadata, Column("id", Integer, primary_key=True), Column("label", String))
    return metadata


async def _migrate_to_first(chain, database):
    """The previous release: its chain at FIRST, two rows written by it."""
    config = Config()
    config.set_main_option("script_location", str(chain.path))
    await asyncio.to_thread(command.upgrade, config, FIRST)
    async with database.begin() as conn:
        await conn.execute(text("INSERT INTO widget (id, name) VALUES (1, 'a'), (2, 'b')"))


async def _stamp(database):
    async with database.connect() as conn:
        return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()


async def _tables(database):
    async with database.connect() as conn:
        return set(await conn.run_sync(lambda c: inspect(c).get_table_names()))


async def _widgets(database):
    async with database.connect() as conn:
        return (await conn.execute(text("SELECT id, name FROM widget ORDER BY id"))).all()


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_schema_behind_the_head_is_upgraded_and_its_rows_kept(chain, database, caplog):
    await _migrate_to_first(chain, database)
    chain.add(_SECOND_FILE)

    with caplog.at_level(logging.INFO):
        outcome = await create_all_and_stamp(
            database,
            _widget_and_gadget(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    assert outcome.action is SchemaInitResult.ALREADY_MANAGED
    assert outcome.upgraded_from == FIRST
    assert outcome.missing_model_tables == frozenset()
    assert outcome.consumer_should_wait is False
    assert await _stamp(database) == SECOND
    assert "gadget" in await _tables(database)
    assert await _widgets(database) == [(1, "a"), (2, "b")]
    messages = [r.getMessage() for r in caplog.records]
    assert "Service 'widgets': upgraded schema 'None' from revision 0001 to 0002." in messages
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_with_migrate_off_a_schema_behind_the_head_is_left_and_warned_about(
    chain, database, caplog
):
    await _migrate_to_first(chain, database)
    chain.add(_SECOND_FILE)

    with caplog.at_level(logging.WARNING):
        outcome = await create_all_and_stamp(
            database,
            _widget_and_gadget(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=False,
        )

    assert outcome.upgraded_from is None
    assert outcome.missing_model_tables == frozenset({"gadget"})
    assert await _stamp(database) == FIRST
    assert "gadget" not in await _tables(database)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "make migrate" in warnings[0]


async def test_a_schema_at_the_head_starts_with_no_upgrade_call(
    chain, database, caplog, monkeypatch
):
    await _migrate_to_first(chain, database)
    calls = []
    monkeypatch.setattr(schema_init, "_alembic_upgrade_head", calls.append)

    with caplog.at_level(logging.INFO):
        outcome = await create_all_and_stamp(
            database,
            _widget_only(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    assert calls == []
    assert outcome.upgraded_from is None and outcome.waited_for_lock is False
    assert await _stamp(database) == FIRST
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not [r for r in caplog.records if "upgrad" in r.getMessage()]


async def test_a_fresh_schema_with_migrate_on_is_created_and_stamped_as_before(chain, database):
    outcome = await create_all_and_stamp(
        database,
        _widget_only(),
        schema=None,
        script_location=chain.path,
        service="widgets",
        migrate=True,
    )
    assert outcome.action is SchemaInitResult.STAMPED_FRESH
    assert outcome.upgraded_from is None
    assert await _stamp(database) == FIRST


async def test_a_schema_stamped_by_a_newer_build_is_refused_and_left_as_it_is(
    chain, database, caplog
):
    await _migrate_to_first(chain, database)
    async with database.begin() as conn:
        await conn.execute(text("UPDATE alembic_version SET version_num = '0007_newer'"))

    with caplog.at_level(logging.INFO), pytest.raises(SchemaStartRefused) as refused:
        await create_all_and_stamp(
            database,
            _widget_only(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    line = (
        "Service 'widgets': schema 'None' is stamped at revision 0007_newer, which is not "
        "in this build's migration chain (head 0001): a newer build migrated it. The "
        "service does not start on it and migrates nothing down. Start the newer build, "
        "downgrade the schema with it, or set DB_MIGRATE_ON_START=false to start on it "
        "anyway (docs/OPERATIONS.md, Upgrade path)."
    )
    assert str(refused.value) == line
    errors = _errors(caplog)
    assert [r.getMessage() for r in errors] == [line]
    assert errors[0].reason == "newer_schema"
    assert await _stamp(database) == "0007_newer"
    assert await _widgets(database) == [(1, "a"), (2, "b")]


async def test_a_stamped_schema_whose_chain_cannot_be_read_is_refused(
    chain, database, caplog, tmp_path
):
    await _migrate_to_first(chain, database)
    missing = tmp_path / "no-migrations-here"

    with caplog.at_level(logging.INFO), pytest.raises(SchemaStartRefused) as refused:
        await create_all_and_stamp(
            database,
            _widget_only(),
            schema=None,
            script_location=missing,
            service="widgets",
            migrate=True,
        )

    line = (
        "Service 'widgets': schema 'None' is stamped at revision 0001, and this build's "
        f"migration chain at {missing} could not be read (CommandError), so the service "
        "cannot tell whether the schema is at its head. The service does not start. Fix the "
        "image, or set DB_MIGRATE_ON_START=false to start without the check "
        "(docs/OPERATIONS.md, Upgrade path)."
    )
    assert str(refused.value) == line
    assert [r.getMessage() for r in _errors(caplog)] == [line]
    assert _errors(caplog)[0].error_class == "CommandError"


async def test_a_failed_upgrade_is_refused_with_the_class_name_only_and_no_chained_text(
    chain, database, caplog
):
    await _migrate_to_first(chain, database)
    chain.add(_FAILING_SECOND_FILE)

    with caplog.at_level(logging.INFO), pytest.raises(SchemaStartRefused) as refused:
        await create_all_and_stamp(
            database,
            _widget_only(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    line = (
        "Service 'widgets': upgrading schema 'None' from revision 0001 to 0002 failed with "
        "OperationalError; the schema is still at revision 0001. The service does not "
        "start. Fix the cause and start it again, or set DB_MIGRATE_ON_START=false and run "
        "the migration by hand (docs/OPERATIONS.md, Upgrade path)."
    )
    assert str(refused.value) == line
    errors = _errors(caplog)
    assert [r.getMessage() for r in errors] == [line]
    assert errors[0].reason == "upgrade_failed" and errors[0].error_class == "OperationalError"
    # Nothing of the database's own text, in the log or in the traceback uvicorn prints.
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    printed = "".join(traceback.format_exception(refused.value))
    for text_of_the_database in ("no_such_table_for_issue_1349", "secret_marker_column"):
        assert text_of_the_database not in printed
        assert all(text_of_the_database not in r.getMessage() for r in caplog.records)
    assert await _stamp(database) == FIRST
    assert await _widgets(database) == [(1, "a"), (2, "b")]


async def test_an_upgrade_that_leaves_the_schema_short_of_the_head_is_refused(
    chain, database, caplog
):
    await _migrate_to_first(chain, database)
    chain.add(_SECOND_FILE)
    chain.env(_IDLE_ENV_PY)

    with caplog.at_level(logging.INFO), pytest.raises(SchemaStartRefused) as refused:
        await create_all_and_stamp(
            database,
            _widget_and_gadget(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    line = (
        "Service 'widgets': upgrading schema 'None' from revision 0001 ran, but the schema "
        "is still at revision 0001, not at this build's head 0002. The service does not "
        "start. Fix the cause and start it again, or set DB_MIGRATE_ON_START=false and run "
        "the migration by hand (docs/OPERATIONS.md, Upgrade path)."
    )
    assert str(refused.value) == line
    assert [r.getMessage() for r in _errors(caplog)] == [line]
    assert _errors(caplog)[0].reason == "not_at_head"


async def test_an_upgrade_whose_stamp_cannot_be_read_afterwards_is_refused(chain, database, caplog):
    await _migrate_to_first(chain, database)
    chain.add(_SECOND_FILE)
    chain.env(_UNREADABLE_STAMP_ENV_PY)

    with caplog.at_level(logging.INFO), pytest.raises(SchemaStartRefused) as refused:
        await create_all_and_stamp(
            database,
            _widget_and_gadget(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    line = (
        "Service 'widgets': upgrading schema 'None' from revision 0001 ran, but its revision "
        "could not be read afterwards (OperationalError), so the service cannot tell whether "
        "it is at this build's head 0002. The service does not start. Fix the cause and "
        "start it again, or set DB_MIGRATE_ON_START=false and run the migration by hand "
        "(docs/OPERATIONS.md, Upgrade path)."
    )
    assert str(refused.value) == line
    errors = _errors(caplog)
    assert [r.getMessage() for r in errors] == [line]
    assert errors[0].reason == "not_at_head" and errors[0].error_class == "OperationalError"
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    # The read's own text ("no such column: version_num") reaches neither the log nor
    # the traceback, and the service never logs the upgrade as done.
    printed = "".join(traceback.format_exception(refused.value))
    for record in caplog.records:
        assert "no such column" not in record.getMessage()
        assert "upgraded schema" not in record.getMessage()
    assert "no such column" not in printed


async def test_a_stamp_with_no_model_table_is_reported_not_upgraded(
    chain, database, caplog, monkeypatch
):
    await _migrate_to_first(chain, database)
    chain.add(_SECOND_FILE)
    async with database.begin() as conn:
        await conn.execute(text("DROP TABLE widget"))
    calls = []
    monkeypatch.setattr(schema_init, "_alembic_upgrade_head", calls.append)

    with caplog.at_level(logging.WARNING):
        outcome = await create_all_and_stamp(
            database,
            _widget_and_gadget(),
            schema=None,
            script_location=chain.path,
            service="widgets",
            migrate=True,
        )

    assert calls == []
    assert outcome.upgraded_from is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "none of the service's model tables exist" in warnings[0]
    # The line states the condition and what an upgrade would replay; it does not
    # claim that an upgrade could repair nothing.
    assert (
        "Startup changes nothing on it, and `make migrate` runs only the revisions after "
        "the stamp, so it does not recreate the tables of the stamp's own revision or "
        "those before it." in warnings[0]
    )


# -- Where the revisions find their schema (issue #1830) ---------------------------

SCHEMA_FILES_VARIABLE = "HERD_SCHEMA_UPGRADE_TEST_DIR"
ATTACHED = ("svc", "other")

# A service env.py WITHOUT the export step, so only create_all_and_stamp's own step can
# set DB_SCHEMA: every connection attaches the schemas `svc` and `other` (SQLite's
# schemas are attached files), and the version table lives in `svc`, the schema the
# caller passes, as a service's env.py puts it in `settings.db_schema`.
_ATTACHING_ENV_PY = f"""
import os
from alembic import context
from sqlalchemy import create_engine, event, pool

engine = create_engine(os.environ["{URL_VARIABLE}"], poolclass=pool.NullPool)

@event.listens_for(engine, "connect")
def _attach(dbapi_connection, record):
    for name in {ATTACHED!r}:
        path = os.path.join(os.environ["{SCHEMA_FILES_VARIABLE}"], name + ".sqlite")
        dbapi_connection.execute(f"ATTACH DATABASE '{{path}}' AS {{name}}")

with engine.connect() as connection:
    context.configure(connection=connection, version_table_schema="svc")
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
"""

# Revisions that read their schema at import, as every service revision does.
_SCHEMA_FIRST_FILE = _FIRST_FILE.replace(
    "import sqlalchemy as sa",
    'import os\nimport sqlalchemy as sa\n_schema = os.environ.get("DB_SCHEMA") or None',
).replace('sa.Column("name", sa.String))', 'sa.Column("name", sa.String), schema=_schema)')
_SCHEMA_SECOND_FILE = _SECOND_FILE.replace(
    "import sqlalchemy as sa",
    'import os\nimport sqlalchemy as sa\n_schema = os.environ.get("DB_SCHEMA") or None',
).replace('sa.Column("label", sa.String))', 'sa.Column("label", sa.String), schema=_schema)')


def _attach_on_connect(engine, directory):
    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, record):
        cursor = dbapi_connection.cursor()
        for name in ATTACHED:
            cursor.execute(f"ATTACH DATABASE '{directory / (name + '.sqlite')}' AS {name}")
        cursor.close()


def _svc_models():
    metadata = MetaData()
    for name, column in (("widget", "name"), ("gadget", "label")):
        Table(
            name,
            metadata,
            Column("id", Integer, primary_key=True),
            Column(column, String),
            schema="svc",
        )
    return metadata


async def _tables_by_schema(engine):
    def read(connection):
        inspector = inspect(connection)
        return {
            schema or "main": set(inspector.get_table_names(schema=schema))
            for schema in (None, *ATTACHED)
        }

    async with engine.connect() as conn:
        return await conn.run_sync(read)


@pytest.mark.parametrize(
    ("preset", "expected_schema"),
    [
        # Unset: the revisions run in the schema the caller passed.
        (None, "svc"),
        # Set: the set value is used as it is, never replaced.
        ("svc", "svc"),
        ("other", "other"),
        # Set and empty: the database's default schema, as the revisions read "".
        ("", "main"),
    ],
)
async def test_the_upgrade_at_start_runs_the_revisions_in_db_schema_or_else_the_callers_schema(
    chain, database, tmp_path, monkeypatch, preset, expected_schema
):
    monkeypatch.setenv(SCHEMA_FILES_VARIABLE, str(tmp_path))
    chain.env(_ATTACHING_ENV_PY)
    (chain.path / "versions" / f"{FIRST}.py").write_text(_SCHEMA_FIRST_FILE)
    _attach_on_connect(database, tmp_path)
    # The previous release, run with DB_SCHEMA=svc: widget and the stamp are in svc.
    monkeypatch.setenv("DB_SCHEMA", "svc")
    config = Config()
    config.set_main_option("script_location", str(chain.path))
    await asyncio.to_thread(command.upgrade, config, FIRST)
    chain.add(_SCHEMA_SECOND_FILE)
    if preset is None:
        monkeypatch.delenv("DB_SCHEMA")
    else:
        monkeypatch.setenv("DB_SCHEMA", preset)

    outcome = await create_all_and_stamp(
        database,
        _svc_models(),
        schema="svc",
        script_location=chain.path,
        service="widgets",
        migrate=True,
    )

    assert outcome.upgraded_from == FIRST
    tables = await _tables_by_schema(database)
    assert {schema for schema, names in tables.items() if "gadget" in names} == {expected_schema}
    assert tables["svc"] >= {"widget", "alembic_version"}
    assert os.environ.get("DB_SCHEMA") == ("svc" if preset is None else preset)


@pytest.mark.parametrize(
    ("preset", "db_schema", "expected"),
    [
        (None, "execution", "execution"),
        ("execution", "execution", "execution"),
        ("elsewhere", "execution", "elsewhere"),
        ("", "execution", ""),
        (None, "", None),
        (None, None, None),
        ("elsewhere", "", "elsewhere"),
        ("elsewhere", None, "elsewhere"),
    ],
)
def test_export_db_schema_sets_only_an_unset_variable_and_only_to_a_schema(
    monkeypatch, preset, db_schema, expected
):
    monkeypatch.setenv(schema_init.DB_SCHEMA_VARIABLE, "placeholder")
    if preset is None:
        monkeypatch.delenv(schema_init.DB_SCHEMA_VARIABLE)
    else:
        monkeypatch.setenv(schema_init.DB_SCHEMA_VARIABLE, preset)

    schema_init.export_db_schema(db_schema)

    assert os.environ.get("DB_SCHEMA") == expected
    assert schema_init.DB_SCHEMA_VARIABLE == "DB_SCHEMA"
