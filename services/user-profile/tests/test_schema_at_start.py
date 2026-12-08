"""The user-profile service brings its schema to what it needs when it starts
(OPS-SCHEMA-2, OPS-SCHEMA-11, OPS-SCHEMA-13).

The rest of this suite builds its tables with `Base.metadata.create_all` and never runs
the app's lifespan, so none of it sees what the service does at start. Here each start
is a process of its own (`tests/_subprocess_probe.py`): it imports `app.main` with
`DATABASE_URL` naming a SQLite file under the test's temporary directory, an empty
`DB_SCHEMA`, and the `DB_MIGRATE_ON_START` the test names, and sends the app the ASGI
lifespan messages uvicorn sends. The test then reads the database file with the
standard library's `sqlite3`:

- on an empty database the start creates `user_preferences` and stamps the head of the
  service's own migration chain, `services/user-profile/migrations`, read here from
  that directory with Alembic's `ScriptDirectory`;
- on a database stamped at a revision the chain does not hold, with
  `DB_MIGRATE_ON_START` on, the start is refused with the line that names the service,
  the stamp, and the head, and the file is left byte for byte as it was; with it off,
  the service starts and the file is left as it was too.

What these tests do not pin: the `schema` argument of the lifespan's
`create_all_and_stamp` call. SQLite has no schemas, so the suite's empty `DB_SCHEMA` is
the default schema, and a lifespan that passed `schema=None` in place of
`settings.db_schema` passes every test here. It passes the repo-root guards too:
`tests/unit/test_schema_placement_and_logging_wiring.py` reads the schema of the model
tables and `tests/unit/test_schema_upgrade_wiring.py` the call's `migrate` and
`service`, neither the `schema` argument. Only
`tests/integration/test_schema_heads_after_start.py` sees it, against Postgres: it reads
each service's `<schema>.alembic_version`, and needs a running stack. SQLite takes no
advisory lock (OPS-SCHEMA-12). Not seen either: an upgrade of a schema
stamped behind the head, which `services/common/tests/test_schema_upgrade_on_start.py`
covers with a chain of its own.
"""

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests._subprocess_probe import LIFESPAN, run_probe

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
UNKNOWN_STAMP = "9999_from_a_newer_build"
STARTED = ["lifespan.startup.complete", "lifespan.shutdown.complete"]

_PROBE = (
    LIFESPAN
    + """
import app.main

sent, error, _ = asyncio.run(run_lifespan(app.main.app))
report({"sent": sent, "error": error})
"""
)


def _chain_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


def _start(database: Path, migrate: str | None) -> dict:
    """One start of the service against the SQLite file `database`, with
    `DB_MIGRATE_ON_START` set to `migrate` (None: unset, the default)."""
    result, _ = run_probe(
        _PROBE,
        {
            "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
            "DB_SCHEMA": "",
            "DB_MIGRATE_ON_START": migrate,
        },
        database.parent,
    )
    return result


def _tables(database: Path) -> set[str]:
    with closing(sqlite3.connect(database)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {row[0] for row in rows}


def _stamps(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


@pytest.fixture(scope="module")
def started_database(tmp_path_factory) -> tuple[Path, dict]:
    """A database file one start of the service made from nothing, and that start's
    probe result."""
    database = tmp_path_factory.mktemp("started") / "db.sqlite"
    assert not database.exists()
    return database, _start(database, None)


@pytest.fixture
def stamped_by_a_newer_build(started_database, tmp_path) -> Path:
    """A copy of the started database whose stamp is a revision this build's chain does
    not hold, as a newer build leaves it."""
    database = tmp_path / "db.sqlite"
    shutil.copyfile(started_database[0], database)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (UNKNOWN_STAMP,))
        conn.commit()
    assert _stamps(database) == [UNKNOWN_STAMP]
    return database


def test_a_start_on_an_empty_database_creates_the_table_and_stamps_the_chain_head(
    started_database,
):
    database, result = started_database
    assert result == {"sent": STARTED, "error": None}
    assert _tables(database) == {"user_preferences", "alembic_version"}
    assert _stamps(database) == [_chain_head()]


def test_a_start_on_a_schema_a_newer_build_stamped_is_refused_naming_the_service(
    stamped_by_a_newer_build,
):
    before = stamped_by_a_newer_build.read_bytes()
    result = _start(stamped_by_a_newer_build, "true")
    assert result["sent"] == ["lifespan.startup.failed"]
    assert result["error"] == [
        "SchemaStartRefused",
        f"Service 'user-profile': schema 'None' is stamped at revision {UNKNOWN_STAMP}, "
        f"which is not in this build's migration chain (head {_chain_head()}): a newer "
        "build migrated it. The service does not start on it and migrates nothing down. "
        "Start the newer build, downgrade the schema with it, or set "
        "DB_MIGRATE_ON_START=false to start on it anyway (docs/OPERATIONS.md, Upgrade path).",
    ]
    assert _stamps(stamped_by_a_newer_build) == [UNKNOWN_STAMP]
    assert stamped_by_a_newer_build.read_bytes() == before


def test_with_migrate_on_start_off_the_service_starts_on_that_schema_and_leaves_it(
    stamped_by_a_newer_build,
):
    before = stamped_by_a_newer_build.read_bytes()
    result = _start(stamped_by_a_newer_build, "false")
    assert result == {"sent": STARTED, "error": None}
    assert _stamps(stamped_by_a_newer_build) == [UNKNOWN_STAMP]
    assert _tables(stamped_by_a_newer_build) == {"user_preferences", "alembic_version"}
    assert stamped_by_a_newer_build.read_bytes() == before
