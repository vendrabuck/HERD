"""Upgrade at start against real Postgres and real service chains (issue #1349).

Each test creates a database of its own on the server `HERD_TEST_PG_DSN` names
(`herd_upgrade_<random>`, set up by `infra/postgres/init.sql` as on a fresh volume,
dropped `WITH (FORCE)` after), so it writes nothing to the database the DSN names and
needs the CREATEDB privilege. A service's own code runs in a child process started in
its directory (`_schema_upgrade_child.py`), whose database URL spells the user name
with a percent-encoded first character: every child's `migrations/env.py` must hand
Alembic that URL escaped (`alembic_config_value`), or it stops before connecting.

- `test_a_used_schema_of_a_real_chain_is_upgraded_at_start_and_its_rows_kept`: for
  secrets and user-profile, the chain is run to revision 0001 (the release before),
  rows are written to it, and the service's start brings it to its chain's head,
  keeping every row; secrets' 0003 marks only the webhook signing key as managed. A
  second start finds the head and runs nothing.
- `test_two_starts_racing_one_schema_apply_the_upgrade_once`: the suite holds the
  schema's startup lock (`schema_upgrade_lock_key`) while two secrets starts are
  launched; both must wait on it (two advisory lock waits on the database), and once
  it is released exactly one upgrades, and the other finds the head after waiting.
- `test_a_failed_upgrade_on_postgres_keeps_the_schema_at_its_old_revision`: a chain
  of three revisions, the third refused by the database, run from the first on a
  used schema: the start is refused, and neither the second revision's column nor a
  new stamp is kept, since the upgrade runs in one transaction.

Skipped, connecting to nothing, unless HERD_TEST_PG_DSN names a database (issue
#1401); HERD_TEST_PG_REQUIRED=1 turns any skip into an error. The rule lives in ONE
helper, herd_common.pg_live_suite.pg_live_target.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from herd_common.advisory_lock import session_try_lock, session_unlock
from herd_common.pg_live_suite import pg_live_target
from herd_common.schema_init import (
    SchemaStartRefused,
    create_all_and_stamp,
    schema_upgrade_lock_key,
)
from sqlalchemy import Column, Integer, MetaData, String, Table, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests._migration_parity import (
    SERVICES_DIR,
    _create_databases,
    _database_url,
    _drop_databases,
    child_environment,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

CHILD_SCRIPT = Path(__file__).with_name("_schema_upgrade_child.py")
CHILD_TIMEOUT_SECONDS = 300
WAIT_SECONDS = 120
OLD_REVISION = "0001"


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
def database():
    """A database of the test's own, init.sql applied; dropped after."""
    name = f"herd_upgrade_{uuid.uuid4().hex[:12]}"
    asyncio.run(_create_databases(PG_DSN, [name]))
    try:
        yield name
    finally:
        asyncio.run(_drop_databases(PG_DSN, [name]))


def _encoded_user_url(database: str) -> str:
    """The database's URL with the user name's first character percent-encoded: the
    same login, a `%` in the text."""
    url = _database_url(PG_DSN, database)
    user = make_url(url).username or ""
    plain = f"//{quote(user, safe='')}:"
    assert plain in url
    encoded = f"//%{ord(user[0]):02X}{quote(user[1:], safe='')}:"
    return url.replace(plain, encoded, 1)


def _child(service: str, database: str, work_dir: Path, *args: str) -> subprocess.Popen:
    url = _encoded_user_url(database)
    output = work_dir / f"{service}-{uuid.uuid4().hex[:8]}.json"
    process = subprocess.Popen(
        [sys.executable, str(CHILD_SCRIPT), str(output), *args],
        cwd=SERVICES_DIR / service,
        env=child_environment(url, url, work_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    process.output_path = output  # type: ignore[attr-defined]
    return process


def _result(process: subprocess.Popen) -> dict:
    _, stderr = process.communicate(timeout=CHILD_TIMEOUT_SECONDS)
    output: Path = process.output_path  # type: ignore[attr-defined]
    result = json.loads(output.read_text()) if output.exists() else {"error": "no result"}
    assert result.get("error") is None, f"{result.get('error')}\nstderr tail:\n{stderr[-3000:]}"
    return result


def _run(service: str, database: str, work_dir: Path, *args: str) -> dict:
    return _result(_child(service, database, work_dir, *args))


def _head(service: str) -> str:
    config = Config()
    config.set_main_option("script_location", str(SERVICES_DIR / service / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


async def _rows(database: str, sql: str, params: dict | None = None) -> list[tuple]:
    engine = create_async_engine(_database_url(PG_DSN, database))
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params or {})
            return [tuple(row) for row in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


# -- Used rows per service: what the release before wrote, and what must remain. ------

_KEY_ID, _OTHER_ID = uuid.uuid4(), uuid.uuid4()
_USER_A, _USER_B = uuid.uuid4(), uuid.uuid4()

_SEED = {
    "secrets": [
        "INSERT INTO secrets.key_versions (version, wrapped_dek) VALUES (1, '\\x0102')",
        "INSERT INTO secrets.secrets (id, name, type, ciphertext, nonce, key_version) VALUES "
        f"('{_KEY_ID}', 'webhook-signing-key-{_KEY_ID}', 'webhook', '\\xaa', '\\xbb', 1), "
        f"('{_OTHER_ID}', 'lab-router-login', 'ssh', '\\xcc', '\\xdd', 1)",
    ],
    "user-profile": [
        "INSERT INTO user_profile.user_preferences (user_id, saved_filters, page_sizes, extras) "
        f'VALUES (\'{_USER_A}\', \'{{"devices": {{"q": "leaf"}}}}\', \'{{"devices": 50}}\', '
        f"'{{}}'), ('{_USER_B}', '{{}}', '{{}}', '{{\"theme\": \"dark\"}}')",
    ],
}

_AFTER = {
    "secrets": (
        "SELECT name, type, ciphertext, nonce, key_version, managed_by FROM secrets.secrets "
        "ORDER BY name",
        [
            ("lab-router-login", "ssh", b"\xcc", b"\xdd", 1, None),
            (f"webhook-signing-key-{_KEY_ID}", "webhook", b"\xaa", b"\xbb", 1, "integration"),
        ],
    ),
    "user-profile": (
        "SELECT user_id, saved_filters, page_sizes, extras FROM user_profile.user_preferences "
        "ORDER BY user_id",
        sorted(
            [
                (_USER_A, {"devices": {"q": "leaf"}}, {"devices": 50}, {}),
                (_USER_B, {}, {}, {"theme": "dark"}),
            ],
            key=lambda row: row[0],
        ),
    ),
}

_SCHEMA = {"secrets": "secrets", "user-profile": "user_profile"}


async def _seed(service: str, database: str) -> None:
    for statement in _SEED[service]:
        await _rows(database, statement)


async def _stamp(database: str, schema: str | None) -> str:
    table = f"{schema}.alembic_version" if schema else "alembic_version"
    return (await _rows(database, f"SELECT version_num FROM {table}"))[0][0]


@pytest.mark.parametrize("service", ["secrets", "user-profile"])
def test_a_used_schema_of_a_real_chain_is_upgraded_at_start_and_its_rows_kept(
    service, database, tmp_path
):
    head = _head(service)
    assert head != OLD_REVISION
    _run(service, database, tmp_path, "prepare", OLD_REVISION)
    asyncio.run(_seed(service, database))
    assert asyncio.run(_stamp(database, _SCHEMA[service])) == OLD_REVISION

    started = _run(service, database, tmp_path, "start")

    assert started.get("refused") is None, started.get("refused")
    assert started["upgraded_from"] == OLD_REVISION
    assert started["missing_model_tables"] == []
    assert (
        f"Service '{service}': upgraded schema '{_SCHEMA[service]}' from revision "
        f"{OLD_REVISION} to {head}." in started["messages"]
    )
    assert asyncio.run(_stamp(database, _SCHEMA[service])) == head
    query, expected = _AFTER[service]
    assert asyncio.run(_rows(database, query)) == expected

    again = _run(service, database, tmp_path, "start")
    assert again.get("refused") is None and again["upgraded_from"] is None
    assert not [m for m in again["messages"] if "upgrad" in m]
    assert asyncio.run(_rows(database, query)) == expected


async def _advisory_waits(database: str) -> int:
    rows = await _rows(
        database,
        "SELECT count(*) FROM pg_stat_activity WHERE datname = :name "
        "AND wait_event_type = 'Lock' AND wait_event = 'advisory'",
        {"name": database},
    )
    return rows[0][0]


def test_two_starts_racing_one_schema_apply_the_upgrade_once(database, tmp_path):
    service, schema = "secrets", "secrets"
    head = _head(service)
    _run(service, database, tmp_path, "prepare", OLD_REVISION)
    asyncio.run(_seed(service, database))

    async def race() -> tuple[dict, dict]:
        engine = create_async_engine(_database_url(PG_DSN, database))
        try:
            async with engine.connect() as holder:
                key = schema_upgrade_lock_key(schema)
                assert await session_try_lock(holder, key) is True
                await holder.commit()
                first = _child(service, database, tmp_path, "start")
                second = _child(service, database, tmp_path, "start")
                loop = asyncio.get_running_loop()
                deadline = loop.time() + WAIT_SECONDS
                while await _advisory_waits(database) < 2:
                    assert first.poll() is None and second.poll() is None, (
                        "a start finished while the suite held the lock: "
                        f"{_result(first) if first.poll() is not None else _result(second)}"
                    )
                    assert loop.time() < deadline, "the two starts never waited on the lock"
                    await asyncio.sleep(0.05)
                await session_unlock(holder, key)
                await holder.commit()
            return (
                await asyncio.to_thread(_result, first),
                await asyncio.to_thread(_result, second),
            )
        finally:
            await engine.dispose()

    results = asyncio.run(race())

    assert [r.get("refused") for r in results] == [None, None], results
    assert all(r["waited_for_lock"] for r in results)
    upgraded = sorted((r["upgraded_from"] or "") for r in results)
    assert upgraded == ["", OLD_REVISION], "the upgrade must run exactly once"
    waiter = next(r for r in results if r["upgraded_from"] is None)
    assert (
        f"Service '{service}': schema '{schema}' is at revision {head} after the wait; "
        "another process did the work." in waiter["messages"]
    )
    assert asyncio.run(_stamp(database, schema)) == head
    query, expected = _AFTER[service]
    assert asyncio.run(_rows(database, query)) == expected


# -- A failed multi-revision upgrade on Postgres ---------------------------------------

_ENV_PY = """
import asyncio, os
from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

def run(connection):
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()

async def main():
    url = os.environ["HERD_SCHEMA_UPGRADE_LIVE_URL"]
    engine = create_async_engine(url, poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(run)
    await engine.dispose()

asyncio.run(main())
"""


def _revision(revision: str, down: str | None, body: str) -> str:
    return (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        f"revision = {revision!r}\ndown_revision = {down!r}\n"
        "branch_labels = None\ndepends_on = None\n"
        f"def upgrade():\n    {body}\ndef downgrade():\n    pass\n"
    )


async def test_a_failed_upgrade_on_postgres_keeps_the_schema_at_its_old_revision(
    database, tmp_path, monkeypatch, caplog
):
    location = tmp_path / "migrations"
    (location / "versions").mkdir(parents=True)
    (location / "env.py").write_text(_ENV_PY)
    (location / "versions" / "0001.py").write_text(
        _revision(
            "0001",
            None,
            'op.create_table("widget", sa.Column("id", sa.Integer, primary_key=True), '
            'sa.Column("name", sa.String))',
        )
    )
    url = _database_url(PG_DSN, database)
    monkeypatch.setenv("HERD_SCHEMA_UPGRADE_LIVE_URL", url)
    config = Config()
    config.set_main_option("script_location", str(location))
    await asyncio.to_thread(command.upgrade, config, "0001")
    await _rows(database, "INSERT INTO widget (id, name) VALUES (1, 'a'), (2, 'b')")
    (location / "versions" / "0002.py").write_text(
        _revision("0002", "0001", 'op.add_column("widget", sa.Column("note", sa.String))')
    )
    (location / "versions" / "0003.py").write_text(
        _revision("0003", "0002", 'op.execute("SELECT 1 FROM no_such_table_for_issue_1349")')
    )
    metadata = MetaData()
    Table(
        "widget",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("name", String),
        Column("note", String),
    )

    engine = create_async_engine(url)
    try:
        with pytest.raises(SchemaStartRefused) as refused:
            await create_all_and_stamp(
                engine,
                metadata,
                schema=None,
                script_location=location,
                service="widgets",
                migrate=True,
            )
    finally:
        await engine.dispose()

    assert str(refused.value).startswith(
        "Service 'widgets': upgrading schema 'None' from revision 0001 to 0003 failed with "
        "ProgrammingError; the schema is still at revision 0001. The service does not start."
    )
    assert "no_such_table_for_issue_1349" not in str(refused.value)
    assert all("no_such_table_for_issue_1349" not in r.getMessage() for r in caplog.records)
    assert await _stamp(database, None) == "0001"
    columns = await _rows(
        database,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'widget' ORDER BY column_name",
    )
    assert columns == [("id",), ("name",)], "revision 0002's column outlived the failed upgrade"
    assert await _rows(database, "SELECT id, name FROM widget ORDER BY id") == [
        (1, "a"),
        (2, "b"),
    ]
