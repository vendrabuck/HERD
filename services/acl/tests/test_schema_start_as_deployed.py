"""acl's start-up schema step, run the way uvicorn runs it: through the app's own
lifespan (`app.router.lifespan_context`), never by calling `app.main.lifespan`
directly, so an app built without its lifespan fails here too.

The rest of this suite builds its tables itself with `Base.metadata.create_all` and
runs with `DB_SCHEMA=''` (SQLite has no schemas), so none of it sees the lifespan's
`create_all_and_stamp` call or the schema the grants table is declared in.

- `test_a_fresh_database_gets_the_grants_table_in_the_acl_schema_stamped_at_the_head`
  imports `app.main` in a subprocess with `DB_SCHEMA=acl`, as compose passes it, and a
  file SQLite database with a second file attached as the schema `acl` on every
  connection (SQLite's form of a schema), starts the app with Starlette's
  `TestClient`, creates a grant through `POST /grants` (only the admin check is
  overridden), and then reads both files with the standard library's `sqlite3`.
- The other two run in this process on a file SQLite database of their own (the
  module's `engine` is swapped for one on it), which already holds the grants table
  and a grant and is stamped at a revision this build's chain does not contain, as a
  newer build leaves it.
"""

import json
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from app import main as main_module
from app.config import settings
from app.database import Base
from herd_common.schema_init import SchemaStartRefused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

SERVICE_DIR = Path(__file__).resolve().parents[1]
NEWER_REVISION = "9999_from_a_newer_build"


def _chain_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(SERVICE_DIR / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


def _tables(path: Path) -> list[str]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    return [name for (name,) in rows]


_PROBE = """
import json
import sys
import uuid
from pathlib import Path

from sqlalchemy import event
from starlette.testclient import TestClient

import app.database
import app.main
from app.routers.grants import require_admin

folder = Path(sys.argv[1])


@event.listens_for(app.database.engine.sync_engine, "connect")
def attach(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("ATTACH DATABASE ? AS acl", (str(folder / "acl.db"),))
    cursor.close()


admin = str(uuid.uuid4())
app.main.app.dependency_overrides[require_admin] = lambda: {"sub": admin, "role": "admin"}
body = json.loads(sys.argv[2])
with TestClient(app.main.app) as client:
    created = client.post("/grants", json=body)
    listed = client.get("/grants")
result = {
    "admin": admin,
    "created": [created.status_code, created.json()],
    "listed": [listed.status_code, listed.json()],
}
print("PROBE-RESULT " + json.dumps(result), flush=True)
"""


def test_a_fresh_database_gets_the_grants_table_in_the_acl_schema_stamped_at_the_head(
    tmp_path,
):
    """OPS-SCHEMA-2 and IAM-ACL-16 as deployed: on a fresh database the start creates
    the grants table in the schema `DB_SCHEMA` names and stamps that schema at the head
    of acl's own migration chain, before the first request; a grant created then is
    stored there and listed back. The default schema holds nothing."""
    body = {
        "group_id": str(uuid.uuid4()),
        "resource_type": "reservation",
        "resource_id": str(uuid.uuid4()),
        "permission": "manage",
    }
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update(
        {
            "DB_SCHEMA": "acl",
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'main.db'}",
            "HERD_CONFIG_FILE": str(tmp_path / "absent.json"),
        }
    )
    run = subprocess.run(
        [sys.executable, "-c", _PROBE, str(tmp_path), json.dumps(body)],
        cwd=SERVICE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    marker = [line for line in run.stdout.splitlines() if line.startswith("PROBE-RESULT ")]
    assert len(marker) == 1, run.stdout[-3000:]
    result = json.loads(marker[0].removeprefix("PROBE-RESULT "))

    status, created = result["created"]
    assert status == 201, created
    assert {key: created[key] for key in body} == body
    assert created["granted_by"] == result["admin"]
    status, listed = result["listed"]
    assert status == 200
    assert [item["id"] for item in listed["items"]] == [created["id"]]
    assert listed["total"] == 1

    assert _tables(tmp_path / "main.db") == []
    assert _tables(tmp_path / "acl.db") == ["alembic_version", "resource_grants"]
    with sqlite3.connect(tmp_path / "acl.db") as connection:
        stamps = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        rows = connection.execute(
            "SELECT id, group_id, resource_type, resource_id, permission FROM resource_grants"
        ).fetchall()
    assert stamps == [(_chain_head(),)]
    assert [
        (str(uuid.UUID(i)), str(uuid.UUID(g)), t, str(uuid.UUID(r)), p) for i, g, t, r, p in rows
    ] == [
        (
            created["id"],
            body["group_id"],
            body["resource_type"],
            body["resource_id"],
            body["permission"],
        )
    ]


@pytest.fixture
async def newer_database(tmp_path, monkeypatch):
    """A database a newer build migrated: the grants table with one grant in it, and
    a stamp this build's chain does not contain. The app's lifespan uses it."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'acl.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        )
        await conn.execute(text(f"INSERT INTO alembic_version VALUES ('{NEWER_REVISION}')"))
        await conn.execute(
            text(
                "INSERT INTO resource_grants (id, group_id, resource_type, resource_id, "
                "permission) VALUES (:id, :g, 'device', :r, 'view')"
            ),
            {"id": uuid.uuid4().hex, "g": uuid.uuid4().hex, "r": uuid.uuid4().hex},
        )
    monkeypatch.setattr(main_module, "engine", engine)
    yield tmp_path / "acl.db"
    await engine.dispose()


def _state(path: Path) -> tuple[list, int]:
    with sqlite3.connect(path) as connection:
        stamps = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        (grants,) = connection.execute("SELECT count(*) FROM resource_grants").fetchone()
    return stamps, grants


async def test_a_schema_stamped_by_a_newer_build_refuses_the_start(newer_database, monkeypatch):
    """OPS-SCHEMA-11 and OPS-SCHEMA-13 through acl's lifespan: with
    `DB_MIGRATE_ON_START` on, acl's start on a schema a newer build migrated raises
    `SchemaStartRefused` with the line naming the service `acl` (the suite's schema is
    the default one, so the line names it `None`), this build's chain head, and the
    stamp, and leaves the schema as it was."""
    monkeypatch.setattr(settings, "db_migrate_on_start", True)
    with pytest.raises(SchemaStartRefused) as refused:
        async with main_module.app.router.lifespan_context(main_module.app):
            pytest.fail("the start went on")
    assert str(refused.value) == (
        f"Service 'acl': schema 'None' is stamped at revision {NEWER_REVISION}, which is "
        f"not in this build's migration chain (head {_chain_head()}): a newer build "
        "migrated it. The service does not start on it and migrates nothing down. Start "
        "the newer build, downgrade the schema with it, or set DB_MIGRATE_ON_START=false "
        "to start on it anyway (docs/OPERATIONS.md, Upgrade path)."
    )
    assert _state(newer_database) == ([(NEWER_REVISION,)], 1)


async def test_with_migrate_on_start_off_the_same_schema_starts_untouched(
    newer_database, monkeypatch
):
    """OPS-SCHEMA-13's other side: `DB_MIGRATE_ON_START=false` reaches acl's start, which
    then goes on over the same schema (only a warning is logged) and changes nothing
    in it."""
    monkeypatch.setattr(settings, "db_migrate_on_start", False)
    async with main_module.app.router.lifespan_context(main_module.app):
        assert _state(newer_database) == ([(NEWER_REVISION,)], 1)
    assert _state(newer_database) == ([(NEWER_REVISION,)], 1)
