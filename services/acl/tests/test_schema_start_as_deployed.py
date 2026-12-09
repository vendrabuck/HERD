"""acl's start-up schema step, run the way uvicorn runs it: through the app's own
lifespan, in a process that imports `app.main` with what compose passes acl.

The rest of this suite builds its tables itself with `Base.metadata.create_all` and
runs with `DB_SCHEMA=''` (SQLite has no schemas), so none of it sees the lifespan's
`create_all_and_stamp` call or the schema the grants table is declared in.

Each test runs `_PROBE` in a subprocess with `DB_SCHEMA=acl`, as compose passes it,
`DB_MIGRATE_ON_START` set, a `DATABASE_URL` naming a file SQLite database, and a
second file attached as the schema `acl` on every connection any engine opens
(SQLite's form of a schema). The probe starts the app with Starlette's `TestClient`,
which runs the lifespan, overrides only the admin check, and prints what the start
and its requests answered; the test then reads both files with the standard
library's `sqlite3`. Nothing replaces an attribute of `app.main`, `app.database`, or
the settings, so a lifespan that reaches its engine or its settings another way is
tested the same.

- `test_a_fresh_database_gets_the_grants_table_in_the_acl_schema_stamped_at_the_head`
  starts on two empty files and creates a grant through `POST /grants`.
- The other two start on a schema a newer build migrated: `acl.db` already holds the
  grants table with one grant and is stamped at a revision this build's chain does
  not contain.
"""

import json
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.database import Base
from app.models.grant import ResourceGrant
from sqlalchemy import create_engine, text

SERVICE_DIR = Path(__file__).resolve().parents[1]
NEWER_REVISION = "9999_from_a_newer_build"


def _chain_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(SERVICE_DIR / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


def _tables(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    return [name for (name,) in rows]


def _contents(path: Path) -> dict[str, list[tuple]]:
    """Every row of every table in the file, by table."""
    with closing(sqlite3.connect(path)) as connection:
        return {
            table: connection.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
            for table in _tables(path)
        }


_PROBE = """
import json
import sys
import uuid
from pathlib import Path

from herd_common.schema_init import SchemaStartRefused
from sqlalchemy import event
from sqlalchemy.engine import Engine
from starlette.testclient import TestClient

import app.main
from app.routers.grants import require_admin

folder = Path(sys.argv[1])
body = json.loads(sys.argv[2])
schema = sys.argv[3]


@event.listens_for(Engine, "connect")
def attach(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute(f'ATTACH DATABASE ? AS "{schema}"', (str(folder / "acl.db"),))
    cursor.close()


admin = str(uuid.uuid4())
app.main.app.dependency_overrides[require_admin] = lambda: {"sub": admin, "role": "admin"}
result = {"admin": admin, "refused": None, "created": None, "listed": None}
try:
    with TestClient(app.main.app) as client:
        if body is not None:
            created = client.post("/grants", json=body)
            result["created"] = [created.status_code, created.json()]
        listed = client.get("/grants")
        result["listed"] = [listed.status_code, listed.json()]
except SchemaStartRefused as refused:
    result["refused"] = str(refused)
print("PROBE-RESULT " + json.dumps(result), flush=True)
"""


def _run_probe(
    folder: Path, *, migrate_on_start: str, body: dict | None = None, schema: str = "acl"
):
    """Run `_PROBE` on `folder/main.db` with `folder/acl.db` attached as `schema`, which
    `DB_SCHEMA` names; give its result and the JSON log records it wrote."""
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update(
        {
            "DB_SCHEMA": schema,
            "DB_MIGRATE_ON_START": migrate_on_start,
            "DATABASE_URL": f"sqlite+aiosqlite:///{folder / 'main.db'}",
            "HERD_CONFIG_FILE": str(folder / "absent.json"),
        }
    )
    run = subprocess.run(
        [sys.executable, "-c", _PROBE, str(folder), json.dumps(body), schema],
        cwd=SERVICE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    marker = [line for line in run.stdout.splitlines() if line.startswith("PROBE-RESULT ")]
    assert len(marker) == 1, run.stdout[-3000:]
    records = []
    for line in run.stderr.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return json.loads(marker[0].removeprefix("PROBE-RESULT ")), records


def test_a_fresh_database_gets_the_grants_table_in_the_acl_schema_stamped_at_the_head(
    tmp_path,
):
    """OPS-SCHEMA-2 as deployed: on a fresh database the start creates the grants
    table in the schema `DB_SCHEMA` names and stamps that schema at the head of acl's
    own migration chain, before the first request; a grant created then is stored
    there and listed back. The default schema holds nothing."""
    body = {
        "group_id": str(uuid.uuid4()),
        "resource_type": "reservation",
        "resource_id": str(uuid.uuid4()),
        "permission": "manage",
    }
    result, _ = _run_probe(tmp_path, migrate_on_start="true", body=body)

    assert result["refused"] is None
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
    with closing(sqlite3.connect(tmp_path / "acl.db")) as connection:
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


def _newer_database(folder: Path) -> dict[str, str]:
    """Write `folder/acl.db` as a newer build leaves it: the grants table holding one
    grant, and a stamp this build's chain does not contain. Give the grant."""
    grant = {
        "id": uuid.uuid4(),
        "group_id": uuid.uuid4(),
        "resource_type": "device",
        "resource_id": uuid.uuid4(),
        "permission": "view",
    }
    engine = create_engine(f"sqlite:///{folder / 'acl.db'}")
    try:
        with engine.begin() as connection:
            Base.metadata.create_all(connection)
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
            )
            connection.execute(
                text("INSERT INTO alembic_version VALUES (:stamp)"), {"stamp": NEWER_REVISION}
            )
            connection.execute(ResourceGrant.__table__.insert().values(**grant))
    finally:
        engine.dispose()
    return {key: str(value) for key, value in grant.items()}


@pytest.mark.parametrize("schema", ["acl", "acl_elsewhere"])
def test_a_schema_stamped_by_a_newer_build_refuses_the_start(tmp_path, schema):
    """OPS-SCHEMA-11 and OPS-SCHEMA-13 through acl's start: with
    `DB_MIGRATE_ON_START=true` in its environment, acl's start on a schema a newer
    build migrated is refused with `SchemaStartRefused` and one ERROR line, both
    holding the exact text naming the service `acl`, the schema `DB_SCHEMA` names,
    the stamp, and this build's chain head. Neither file changes, and no request is
    served. The schema is the deployed `acl`, and another name, under which a start
    that passed no service name would be named after the schema instead."""
    _newer_database(tmp_path)
    before = _contents(tmp_path / "acl.db")
    assert sorted(before) == ["alembic_version", "resource_grants"]
    assert before["alembic_version"] == [(NEWER_REVISION,)]
    assert len(before["resource_grants"]) == 1

    result, records = _run_probe(tmp_path, migrate_on_start="true", schema=schema)

    line = (
        f"Service 'acl': schema '{schema}' is stamped at revision {NEWER_REVISION}, which is "
        f"not in this build's migration chain (head {_chain_head()}): a newer build "
        "migrated it. The service does not start on it and migrates nothing down. Start "
        "the newer build, downgrade the schema with it, or set DB_MIGRATE_ON_START=false "
        "to start on it anyway (docs/OPERATIONS.md, Upgrade path)."
    )
    assert result["refused"] == line
    assert result["listed"] is None
    refusals = [r for r in records if r.get("action") == "schema_start_refused"]
    assert [(r["level"], r["message"], r["reason"]) for r in refusals] == [
        ("ERROR", line, "newer_schema")
    ]
    assert _contents(tmp_path / "acl.db") == before
    assert _tables(tmp_path / "main.db") == []


def test_with_migrate_on_start_off_the_same_schema_starts_untouched(tmp_path):
    """OPS-SCHEMA-13's other side: with `DB_MIGRATE_ON_START=false` in its environment,
    acl's start on the same schema goes on with one WARNING line naming the stamp and
    the head and no refusal, serves the grant stored there, and changes neither
    file."""
    stored = _newer_database(tmp_path)
    before = _contents(tmp_path / "acl.db")

    result, records = _run_probe(tmp_path, migrate_on_start="false")

    assert result["refused"] is None
    status, listed = result["listed"]
    assert status == 200, listed
    assert listed["total"] == 1
    assert [{key: item[key] for key in stored} for item in listed["items"]] == [stored]
    assert not [r for r in records if r.get("action") == "schema_start_refused"]
    warning = (
        f"Schema 'acl' is stamped at {NEWER_REVISION}, which is not in this build's "
        f"migration chain (head {_chain_head()}): the schema was migrated by a newer "
        "build than this image (a rollback). Startup makes no schema changes; behavior "
        "is read-compatible best-effort until the image and schema versions match again."
    )
    assert [r["level"] for r in records if r.get("message") == warning] == ["WARNING"]
    assert _contents(tmp_path / "acl.db") == before
    assert _tables(tmp_path / "main.db") == []
