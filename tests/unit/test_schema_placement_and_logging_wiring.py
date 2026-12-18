"""Each database service's model tables sit in the schema it is deployed with, and
each service but config installs the JSON log handler at `LOG_LEVEL` when its
`app.main` is imported (issue #1527).

Background. Every service's unit suite pins `DB_SCHEMA=''` (SQLite has no schemas),
where `settings.db_schema or None` and `settings.db_schema and None` both give no
schema, so a model that drops its schema passed every suite while, under the
deployed `DB_SCHEMA`, its table would be declared bare and land wherever Postgres's
database-wide `search_path` resolves the name. Each suite also imports `app.main`
once, so none can see a `setup_logging` call that is missing.

What is checked. The services are the directories under `services/` with an
`app/main.py` (today twelve); the database services are those with an
`app/database.py` (today eleven); every other service must be named, with the reason
it has no database, in `WITHOUT_DATABASE` (today config alone). Each service's `app.main` is
imported in a subprocess of its own (every service's package is named `app`; the
reason is spelled out in `test_compose_settings_wiring._load_settings_fields`), with
`LOG_LEVEL=WARNING` (a value no default has), no config file, a `DATABASE_URL`
nothing connects to (the lifespan is not run), and `DB_SCHEMA` exactly as the base
`docker-compose.yml` passes it to the service of the same name (all eleven pass a
literal today), or unset where it passes none. After `app.main` and every module
under `app.models` (every database service has that package today) are imported:

- the schema the process ends up with (`settings.db_schema`) is not empty and exists
  before the service's tables are created (OPS-SCHEMA-17, `docs/specs/CONVENTIONS.md`):
  a schema of the eleven FROZEN_SCHEMAS (`tests/unit/test_postgres_init_readable.py`)
  is a `CREATE SCHEMA IF NOT EXISTS` line of `infra/postgres/init.sql`; any other
  schema is not a line there (init.sql stays at the eleven, so a fresh volume and an
  upgraded one take the same path) and the service's `app/main.py` holds the text
  `CREATE SCHEMA IF NOT EXISTS` in a string, outside a docstring, before its first
  call of `create_all_and_stamp` in the file (the pure function
  `schema_source_problem`, tested below on fixture inputs in both directions);
- every table on `app.database.Base.metadata` has that schema, every foreign key of
  those tables targets a table in that schema (no cross-schema foreign keys), and
  every named native enum type of their columns has that schema;
- for every service but config, the root logger is at `LOG_LEVEL` and has exactly
  one handler, whose formatter is `herd_common.logging.JSONFormatter`, and
  `uvicorn.access`, `uvicorn.error`, and `sqlalchemy.engine` are set to WARNING
  (OPS-LOG-8);
- for config (OPS-LOG-9), no logger the import created uses `JSONFormatter`, the root
  logger has no handler, no `app` or `app.*` logger has a handler of its own, and none
  of those would emit an INFO record: the record is enabled at the logger's effective
  level and some handler on its propagation path has a level at or below INFO (with no
  handler on that path, the standard library's last-resort handler writes WARNING and
  above only).

What a new service needs. A database service has `app/database.py` exposing `Base`
(from `herd_common.database.make_database`), `app.config.settings.db_schema`, its
models in an `app.models` package (every module there is imported, so a model
nothing else imports is still read), a service of the same name in
`docker-compose.yml` passing `DB_SCHEMA` as a literal, and a schema that exists
before its tables are created: for a service added after 0.9.0, whose schema is not
one of the eleven init.sql creates, a `CREATE SCHEMA IF NOT EXISTS` that its lifespan
runs before `create_all_and_stamp`, as `services/ai-orchestrator/app/main.py` does; such
a service adds no line to init.sql (OPS-SCHEMA-17). A database service with no table
yet is named in `NO_TABLES_YET` with the reason. A service with no database is named
in `WITHOUT_DATABASE`. Each of these, when missing, fails with a message naming the
service and the step.

The placement check is the pure function `placement_problems`, tested below on
fixture reports in both directions.

Limits. The first and third were confirmed with temporary probes when this guard was
written: a bare table on `Base` in a module nothing imports, a bare table on a second
`MetaData` under `app.models`, and a sequence in `public` on `Base.metadata` each left
the guard passing, while the same bare table on `Base` under `app.models` failed it.
The others follow from what the guard reads.

- Only `app.database.Base.metadata` after importing `app.main` and the modules
  under `app.models` is read. A table declared on another `MetaData` (a second
  declarative base), or in a module neither of those imports, is not seen.
- Placement is read from SQLAlchemy's metadata, never from Postgres: what
  `create_all` and the Alembic migrations create is not checked here (migrations
  against models is issue #1348), and raw SQL text that names a table
  (`text(...)`, `op.execute`) is not seen.
- Of the schema-bound objects only tables, foreign key targets, and named native
  enum types are checked; a sequence, or a type created only in a migration, is not.
- The start-path statement is found as text in `app/main.py`, by its position in the
  file, never run: which schema it names, whether the code holding it runs (or runs
  before `create_all_and_stamp`, when it sits in a function the lifespan calls), and
  a statement in another module are not seen. CI's `integration` job starts every
  service on a fresh volume, where init.sql has not created a new service's schema,
  so a statement that does not run first fails that start. The other way round, a
  statement in a helper defined below the lifespan is refused although it would run
  first: keep the helper above the lifespan, or the statement in it.
- `DB_SCHEMA` is read from the base `docker-compose.yml` only, the one file that sets
  it today; `docker-compose.override.yml` and `.env` are not read. A value that is not
  a plain literal fails with a message saying to extend the guard.
- The logging state is the one right after the import, with neither the lifespan run
  nor uvicorn's own logging setup applied (for reservations,
  `services/reservations/tests/test_service_wiring_as_deployed.py` applies uvicorn's
  setup first and checks the lines written). This proves the handler's formatter
  class and the levels, not the content of a line, whose rules (OPS-LOG-1 to
  OPS-LOG-7) are pinned elsewhere. For config, a logger first created after the
  import (inside a function or the lifespan), a handler added later, and a filter on a
  handler or logger are not seen; config writes no line here, so that its lines are
  plain text is inferred from no handler using `JSONFormatter`.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from tests.unit.test_postgres_init_readable import FROZEN_SCHEMAS

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
INIT_SQL = REPO_ROOT / "infra" / "postgres" / "init.sql"

PROBE_LOG_LEVEL = "WARNING"
HELD_AT_WARNING = ("uvicorn.access", "uvicorn.error", "sqlalchemy.engine")
JSON_FORMATTER = "herd_common.logging.JSONFormatter"

_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://dummy:dummy@dummy-host:5432/dummy",
    "SECRET_KEY": "dummy-test-secret-key-not-real-0123456789abcdef",
    "HERD_CONFIG_FILE": "/nonexistent/herd-config.json",
    "LOG_LEVEL": PROBE_LOG_LEVEL,
}

_INTROSPECT = """
import importlib
import importlib.util
import json
import logging
import pkgutil

import sqlalchemy as sa

import app.main  # noqa: F401


def qualified(obj):
    return f"{type(obj).__module__}.{type(obj).__qualname__}"


root = logging.getLogger()
report = {
    "root_level": root.level,
    "handlers": [
        [qualified(h), qualified(h.formatter) if h.formatter else None] for h in root.handlers
    ],
    "held": {name: logging.getLogger(name).level for name in %(held)r},
    "database": None,
}


def info_emitted(logger):
    # The standard library's own decision (Logger.callHandlers), filters aside.
    if not logger.isEnabledFor(logging.INFO):
        return False
    current = logger
    while current is not None:
        if any(handler.level <= logging.INFO for handler in current.handlers):
            return True
        if not current.propagate:
            break
        current = current.parent
    return False


loggers = [root] + [
    logger
    for logger in logging.root.manager.loggerDict.values()
    if isinstance(logger, logging.Logger)
]
report["json_formatter_loggers"] = sorted(
    logger.name
    for logger in loggers
    if any(
        handler.formatter is not None
        and qualified(handler.formatter) == "herd_common.logging.JSONFormatter"
        for handler in logger.handlers
    )
)
report["app_loggers"] = sorted(
    [logger.name, [qualified(h) for h in logger.handlers], info_emitted(logger)]
    for logger in loggers
    if logger.name == "app" or logger.name.startswith("app.")
)
database = None
if importlib.util.find_spec("app.database") is not None:
    database = importlib.import_module("app.database")
if database is not None:
    if importlib.util.find_spec("app.models") is not None:
        models = importlib.import_module("app.models")
        for module in pkgutil.walk_packages(getattr(models, "__path__", []), "app.models."):
            importlib.import_module(module.name)
    from app.config import settings

    base = getattr(database, "Base", None)
    tables = base.metadata.tables if base is not None else {}
    report["database"] = {
        "has_base": base is not None,
        "db_schema": getattr(settings, "db_schema", None),
        "tables": [[key, table.schema] for key, table in sorted(tables.items())],
        "foreign_keys": sorted(
            [key, fk.target_fullname] for key, table in tables.items() for fk in table.foreign_keys
        ),
        "enums": sorted(
            [key, column.name, column.type.name, column.type.schema]
            for key, table in tables.items()
            for column in table.columns
            if isinstance(column.type, sa.Enum) and column.type.native_enum and column.type.name
        ),
    }
print(json.dumps(report))
""" % {"held": HELD_AT_WARNING}


def service_names() -> list[str]:
    return sorted(p.parent.parent.name for p in SERVICES_DIR.glob("*/app/main.py"))


def database_service_names() -> list[str]:
    return sorted(p.parent.parent.name for p in SERVICES_DIR.glob("*/app/database.py"))


SERVICES = service_names()
DATABASE_SERVICES = database_service_names()

# Services with no app/database.py, each with the reason it has no database.
WITHOUT_DATABASE = {
    "config": "the first-startup web UI keeps its settings in files, not in Postgres",
}
# Database services with no table yet, each with the reason. None today.
NO_TABLES_YET: dict[str, str] = {}

_NEW_DATABASE_SERVICE = (
    "a database service needs app/database.py exposing Base (from "
    "herd_common.database.make_database), app.config.settings.db_schema, its models "
    "in an app.models package, a docker-compose.yml service of the same name passing "
    "DB_SCHEMA as a literal, and, for a schema that is not one of the eleven "
    "infra/postgres/init.sql creates, a CREATE SCHEMA IF NOT EXISTS in its lifespan "
    "before create_all_and_stamp (OPS-SCHEMA-17; it adds no line to init.sql)"
)


def init_sql_schemas() -> list[str]:
    return re.findall(r"^CREATE SCHEMA IF NOT EXISTS (\w+);$", INIT_SQL.read_text(), re.M)


START_STATEMENT = "CREATE SCHEMA IF NOT EXISTS"
START_CALL = "create_all_and_stamp"


def _first_start_statement_and_call(main_py: str) -> tuple[tuple | None, tuple | None]:
    """Where `app/main.py` first holds START_STATEMENT in a string (an f-string's text
    included; a docstring or any other bare string statement not) and where it first
    calls START_CALL, as (line, column), or None for the one it lacks."""
    tree = ast.parse(main_py)
    bare = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    statements = [
        (node.lineno, node.col_offset)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and START_STATEMENT in node.value
        and id(node) not in bare
    ]
    calls = [
        (node.lineno, node.col_offset)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == START_CALL)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == START_CALL)
        )
    ]
    return min(statements, default=None), min(calls, default=None)


def schema_source_problem(
    schema: str, frozen: frozenset[str], init_sql: list[str], main_py: str
) -> str | None:
    """Why `schema` may be missing when the service creates its tables, or None
    (OPS-SCHEMA-17)."""
    if schema in frozen:
        if schema in init_sql:
            return None
        return (
            f"DB_SCHEMA {schema!r} is one of the eleven frozen schemas, but "
            "infra/postgres/init.sql does not create it; every release from v0.1.0 to "
            "v0.9.0 created it there, so put its CREATE SCHEMA IF NOT EXISTS line back "
            "(OPS-SCHEMA-17)"
        )
    if schema in init_sql:
        return (
            f"DB_SCHEMA {schema!r} is not one of the eleven frozen schemas, yet "
            "infra/postgres/init.sql creates it; init.sql stays at the eleven, since it "
            "runs only on an empty volume and a deployment upgraded in place would never "
            "run the new line: remove it, and create the schema in the service's lifespan "
            "before create_all_and_stamp (OPS-SCHEMA-17, docs/specs/CONVENTIONS.md)"
        )
    statement, call = _first_start_statement_and_call(main_py)
    if statement is not None and (call is None or statement < call):
        return None
    return (
        f"DB_SCHEMA {schema!r} is not one of the eleven infra/postgres/init.sql creates "
        "and app/main.py runs no CREATE SCHEMA IF NOT EXISTS before create_all_and_stamp; "
        "a service added after 0.9.0 creates its own schema in its lifespan before "
        "create_all_and_stamp, as services/ai-orchestrator/app/main.py does, and adds no "
        "line to init.sql (OPS-SCHEMA-17, docs/specs/CONVENTIONS.md)"
    )


@lru_cache(maxsize=None)
def compose_environment(service: str) -> dict:
    services = yaml.safe_load(COMPOSE_PATH.read_text())["services"]
    assert service in services, (
        f"{service}: no service of that name in docker-compose.yml; this guard reads the "
        "service's DB_SCHEMA from the compose service named like its directory, so add "
        f"one; {_NEW_DATABASE_SERVICE}"
    )
    environment = services[service].get("environment") or {}
    assert isinstance(environment, dict), (
        f"{service}: the compose environment is not a mapping; teach compose_environment "
        "the list form before relying on this guard"
    )
    return environment


def deployed_db_schema_env(service: str) -> str | None:
    """DB_SCHEMA as base compose passes it, or None when compose passes none."""
    value = compose_environment(service).get("DB_SCHEMA")
    if value is None:
        return None
    assert isinstance(value, str) and re.fullmatch(r"\w+", value), (
        f"{service}: DB_SCHEMA in docker-compose.yml is {value!r}, not a plain literal; "
        "this guard imports the models with the deployed value and cannot resolve a "
        "substitution, so extend deployed_db_schema_env before changing it"
    )
    return value


@lru_cache(maxsize=None)
def imported(service: str) -> dict:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update(_ENV)
    env.pop("DB_SCHEMA", None)
    if service in DATABASE_SERVICES:
        schema = deployed_db_schema_env(service)
        if schema is not None:
            env["DB_SCHEMA"] = schema
    result = subprocess.run(
        [sys.executable, "-c", _INTROSPECT],
        cwd=SERVICES_DIR / service,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


def placement_problems(report: dict) -> list[str]:
    """Every way the database part of an import report breaks placement."""
    schema = report["db_schema"]
    problems = []
    if not schema:
        problems.append("the deployed DB_SCHEMA is empty")
    for key, table_schema in report["tables"]:
        if table_schema != schema or not key.startswith(f"{schema}."):
            problems.append(f"table {key} is in schema {table_schema!r}, not {schema!r}")
    for key, target in report["foreign_keys"]:
        parts = target.split(".")
        if len(parts) != 3 or parts[0] != schema:
            problems.append(f"{key} has a foreign key to {target}, outside schema {schema!r}")
    for key, column, type_name, type_schema in report["enums"]:
        if type_schema != schema:
            problems.append(
                f"{key}.{column} uses enum type {type_name} in schema {type_schema!r}, "
                f"not {schema!r}"
            )
    return problems


def test_every_service_is_found():
    assert set(SERVICES) >= {
        "acl",
        "ai-orchestrator",
        "auth",
        "cabling",
        "config",
        "execution",
        "integration",
        "inventory",
        "notifications",
        "reservations",
        "secrets",
        "user-profile",
    }
    no_database = set(SERVICES) - set(DATABASE_SERVICES)
    unlisted = sorted(no_database - set(WITHOUT_DATABASE))
    assert not unlisted, (
        f"{unlisted}: has app/main.py but no app/database.py. If it has no database, "
        f"name it in WITHOUT_DATABASE with the reason; otherwise {_NEW_DATABASE_SERVICE}"
    )
    stale = sorted(set(WITHOUT_DATABASE) - no_database)
    assert not stale, (
        f"{stale}: named in WITHOUT_DATABASE but it has app/database.py or no longer "
        "exists; remove the entry"
    )
    stale = sorted(set(NO_TABLES_YET) - set(DATABASE_SERVICES))
    assert not stale, f"{stale}: named in NO_TABLES_YET but not a database service; remove it"


@pytest.mark.parametrize("service", DATABASE_SERVICES)
def test_the_deployed_schema_exists_before_its_tables(service):
    schema = imported(service)["database"]["db_schema"]
    assert schema, (
        f"{service}: app.config.settings.db_schema is missing or empty; {_NEW_DATABASE_SERVICE}"
    )
    main_py = (SERVICES_DIR / service / "app" / "main.py").read_text()
    problem = schema_source_problem(schema, FROZEN_SCHEMAS, init_sql_schemas(), main_py)
    assert problem is None, f"{service}: {problem}"


@pytest.mark.parametrize("service", DATABASE_SERVICES)
def test_every_model_table_is_in_the_deployed_schema(service):
    report = imported(service)["database"]
    assert report["has_base"], f"{service}: app.database has no Base; {_NEW_DATABASE_SERVICE}"
    if service in NO_TABLES_YET:
        assert not report["tables"], f"{service}: it has tables now; remove it from NO_TABLES_YET"
    else:
        assert report["tables"], (
            f"{service}: no table on app.database.Base.metadata after importing app.main "
            "and every module under app.models. Declare the models in the app.models "
            "package; a database service with no table yet is named in NO_TABLES_YET "
            "with the reason"
        )
    problems = placement_problems(report)
    assert not problems, (
        f"{service}: " + "; ".join(problems) + ". Take the schema from "
        "settings.db_schema: `__table_args__ = {'schema': settings.db_schema or None}` "
        "on the model, `Enum(..., schema=...)` for a native enum type, and a foreign "
        "key target written `<schema>.<table>.<column>` (the reservations models show "
        "the idiom)"
    )


@pytest.mark.parametrize("service", [s for s in SERVICES if s != "config"])
def test_the_root_logger_is_the_json_handler_at_log_level(service):
    report = imported(service)
    assert [formatter for _, formatter in report["handlers"]] == [JSON_FORMATTER], (
        f"{service}: app.main must call herd_common.logging.setup_logging at import "
        f"(OPS-LOG-8); root handlers: {report['handlers']}"
    )
    assert report["root_level"] == logging.getLevelName(PROBE_LOG_LEVEL)
    assert report["held"] == dict.fromkeys(HELD_AT_WARNING, logging.WARNING)


def test_config_logs_through_the_standard_library_with_no_handler_of_its_own():
    """OPS-LOG-9, as far as the import shows it: no logger uses the JSON formatter,
    the root logger and config's own `app` loggers have no handler, and none of
    those loggers would emit an INFO record."""
    report = imported("config")
    assert report["json_formatter_loggers"] == [], (
        "config must not use herd_common.logging.JSONFormatter (OPS-LOG-9)"
    )
    assert report["handlers"] == [], "config must not add a root handler (OPS-LOG-9)"
    own = report["app_loggers"]
    assert own, "config: no app logger exists after import; this check sees nothing"
    with_handlers = [name for name, handlers, _ in own if handlers]
    assert with_handlers == [], f"config loggers with a handler of their own: {with_handlers}"
    emitting_info = [name for name, _, info in own if info]
    assert emitting_info == [], f"config loggers that would emit INFO: {emitting_info}"


# Fixture reports for placement_problems: the honest shape, then each broken one.
_HONEST = {
    "db_schema": "svc",
    "tables": [["svc.a", "svc"], ["svc.b", "svc"]],
    "foreign_keys": [["svc.b", "svc.a.id"]],
    "enums": [["svc.a", "status", "status", "svc"]],
}


def _with(**changes) -> dict:
    return {**_HONEST, **changes}


def test_an_honest_report_has_no_problem():
    assert placement_problems(_HONEST) == []


@pytest.mark.parametrize(
    ("report", "problem"),
    [
        (
            {"db_schema": "", "tables": [], "foreign_keys": [], "enums": []},
            "the deployed DB_SCHEMA is empty",
        ),
        (
            _with(tables=[["svc.a", "svc"], ["b", None]]),
            "table b is in schema None, not 'svc'",
        ),
        (
            _with(tables=[["svc.a", "svc"], ["other.b", "other"]]),
            "table other.b is in schema 'other', not 'svc'",
        ),
        (
            _with(foreign_keys=[["svc.b", "a.id"]]),
            "svc.b has a foreign key to a.id, outside schema 'svc'",
        ),
        (
            _with(foreign_keys=[["svc.b", "other.a.id"]]),
            "svc.b has a foreign key to other.a.id, outside schema 'svc'",
        ),
        (
            _with(enums=[["svc.a", "status", "status", None]]),
            "svc.a.status uses enum type status in schema None, not 'svc'",
        ),
    ],
)
def test_each_broken_placement_is_named(report, problem):
    assert placement_problems(report) == [problem]


# Fixture inputs for schema_source_problem: a frozen set of two, an init.sql that
# creates them, and start paths. AI_MAIN is the real start path of the one service
# that creates its own schema today; the other honest shapes keep the order.
_FROZEN = frozenset({"auth", "acl"})
_INIT = ["auth", "acl"]
AI_MAIN = (SERVICES_DIR / "ai-orchestrator" / "app" / "main.py").read_text()
_OWN = (
    "async def lifespan(app):\n"
    "    async with engine.begin() as conn:\n"
    "        await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS {settings.db_schema}'))\n"
    "    await create_all_and_stamp(engine, Base.metadata, schema=settings.db_schema)\n"
)
_LATE = (
    "async def lifespan(app):\n"
    "    await create_all_and_stamp(engine, Base.metadata)\n"
    "    await conn.execute(text('CREATE SCHEMA IF NOT EXISTS newsvc'))\n"
)
_COMMENT = (
    "async def lifespan(app):\n"
    "    # CREATE SCHEMA IF NOT EXISTS newsvc\n"
    "    await create_all_and_stamp(engine, Base.metadata)\n"
)
_DOCSTRING = (
    '"""Runs CREATE SCHEMA IF NOT EXISTS at start."""\n'
    "async def lifespan(app):\n"
    "    await create_all_and_stamp(engine, Base.metadata)\n"
)


@pytest.mark.parametrize(
    ("schema", "main_py"),
    [
        ("auth", ""),
        ("acl", _OWN),
        ("newsvc", _OWN),
        ("newsvc", AI_MAIN),
        (
            "newsvc",
            "from herd_common import schema_init\n"
            "SQL = 'CREATE SCHEMA IF NOT EXISTS '\n"
            "async def lifespan(app):\n"
            "    await conn.execute(text(SQL + settings.db_schema))\n"
            "    await schema_init.create_all_and_stamp(engine, Base.metadata)\n",
        ),
        (
            "newsvc",
            "async def lifespan(app):\n"
            "    await conn.execute(text('CREATE SCHEMA IF NOT EXISTS x'))\n",
        ),
    ],
)
def test_a_schema_that_exists_before_its_tables_has_no_problem(schema, main_py):
    assert schema_source_problem(schema, _FROZEN, _INIT, main_py) is None


@pytest.mark.parametrize(
    ("schema", "init_sql", "main_py", "said"),
    [
        ("auth", ["acl"], _OWN, "is one of the eleven frozen schemas, but"),
        ("newsvc", [*_INIT, "newsvc"], _OWN, "is not one of the eleven frozen schemas, yet"),
        ("newsvc", _INIT, "", "runs no CREATE SCHEMA IF NOT EXISTS before"),
        ("newsvc", _INIT, _LATE, "runs no CREATE SCHEMA IF NOT EXISTS before"),
        ("newsvc", _INIT, _COMMENT, "runs no CREATE SCHEMA IF NOT EXISTS before"),
        ("newsvc", _INIT, _DOCSTRING, "runs no CREATE SCHEMA IF NOT EXISTS before"),
    ],
)
def test_each_way_a_schema_can_be_missing_is_named(schema, init_sql, main_py, said):
    problem = schema_source_problem(schema, _FROZEN, init_sql, main_py)
    assert problem is not None and said in problem, problem
    assert problem.startswith(f"DB_SCHEMA {schema!r} ") and "OPS-SCHEMA-17" in problem
