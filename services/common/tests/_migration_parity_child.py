"""The per-service half of the migration parity suite (issue #1348).

`test_migration_model_parity_live_pg.py` runs this file once per service, as a child
process whose current directory is that service's directory (`services/<svc>`), so
`app` and `migrations` are that service's own. A child process per service, not an
in-process import, because every service names its package `app`, builds its own
`Settings` and `Base` at import, and its migration modules read `DB_SCHEMA` from the
process environment when they are loaded: one process per chain keeps those apart
without unloading modules.

The parent creates two empty databases for the service, runs
`infra/postgres/init.sql` in each (every service schema and the database's
`search_path`, as on a fresh volume), and starts this file with:

- `DATABASE_URL`: the CHAIN database, which the service's own `migrations/env.py`
  reads through `app.config.settings`;
- `MIGRATION_PARITY_FRESH_URL`: the FRESH database;
- the few settings each service refuses to start without, as throwaway values, a
  `HERD_CONFIG_FILE` that does not exist, and no `DB_SCHEMA`: the schema is the
  service's own `Settings.db_schema` default, which the service's own `env.py` puts
  into the environment in step 2 before the chain's modules load again and run
  (issue #1830; step 1 loads them with the variable unset only to read the heads),
  and which `create_all_and_stamp` in step 3 then finds set, so nothing here sets it;
- `MIGRATION_PARITY_REPLAY_REVISION`, for a service that has one (step 7).

It then, recording each step's outcome in the JSON file named by its one argument:

1. reads the chain's heads from the script directory;
2. runs `alembic upgrade head` on the chain database through the service's own
   `alembic.ini` and `migrations/env.py`, the files `make migrate-<svc>` runs, and
   reads back the stamped revision;
3. imports `app.main`, so `Base.metadata` holds every table a booted service
   declares, and builds the fresh database with the real
   `herd_common.schema_init.create_all_and_stamp`, the path a fresh stack takes;
4. runs `alembic.autogenerate.compare_metadata` of the chain database against
   `Base.metadata` with type and server-default comparison on, rendering each
   difference as (kind, object, detail);
5. snapshots the catalog of both databases (`catalog_snapshot`), for the parent to
   compare;
6. runs `alembic downgrade base` on the chain database and snapshots what is left;
7. when `MIGRATION_PARITY_REPLAY_REVISION` names the chain's head, replays that
   revision on the fresh database (stamped at the revision's parent, then upgraded
   to it) and snapshots the result: a revision written to converge an upgraded
   schema on the models must change nothing on a schema the models built. Named
   but not the head, it is skipped and the result says so.

Nothing here prints a database URL.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from pathlib import Path

FRESH_URL_VARIABLE = "MIGRATION_PARITY_FRESH_URL"
REPLAY_REVISION_VARIABLE = "MIGRATION_PARITY_REPLAY_REVISION"

# Schemas that belong to Postgres itself, never to a chain.
_SYSTEM_SCHEMA_FILTER = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname NOT LIKE 'pg\\_toast%' AND n.nspname NOT LIKE 'pg\\_temp%'"
)


def catalog_snapshot(connection) -> dict:
    """Every user object of the database, from the Postgres catalog, as plain data.

    Covers every schema but the system ones: the schemas; each table (`relkind`
    `r` or `p`) with its persistence (`relpersistence`: permanent or unlogged), its
    columns (type by `format_type`, NOT NULL, default by `pg_get_expr`, identity,
    generated, collation when not the type's default, comment), its constraints by
    name (type, `pg_get_constraintdef`, and comment), its indexes by name
    (`pg_get_indexdef`, which carries the columns or expressions, uniqueness,
    method, and a partial index's predicate, and the index's comment), and its
    comment; enum labels in sort order; domains by base type, NOT NULL, default,
    and each named constraint's `pg_get_constraintdef`; sequences by data type,
    start, increment, minimum, maximum, cache, and cycle; views and materialized
    views by definition; functions by `pg_get_functiondef` (an aggregate by its
    name and arguments only); and triggers that are not internal, by
    `pg_get_triggerdef`. Column ORDER is deliberately not recorded: a column a
    migration adds lands last, where the model may declare it anywhere.
    """
    from sqlalchemy import text

    def rows(sql: str):
        return connection.execute(text(sql)).all()

    snapshot: dict = {
        "schemas": sorted(
            r[0]
            for r in rows(f"SELECT n.nspname FROM pg_namespace n WHERE {_SYSTEM_SCHEMA_FILTER}")
        ),
        "tables": {},
        "types": {},
        "sequences": {},
        "views": {},
        "functions": {},
        "triggers": {},
    }
    tables = snapshot["tables"]
    for schema, name, comment, persistence in rows(
        "SELECT n.nspname, c.relname, obj_description(c.oid, 'pg_class'), "
        "c.relpersistence::text "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE c.relkind IN ('r', 'p') AND {_SYSTEM_SCHEMA_FILTER}"
    ):
        tables[f"{schema}.{name}"] = {
            "comment": comment,
            "persistence": persistence,
            "columns": {},
            "constraints": {},
            "indexes": {},
        }
    for (
        schema,
        table,
        column,
        type_,
        not_null,
        default,
        identity,
        generated,
        collation,
        comment,
    ) in rows(
        "SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod), "
        "a.attnotnull, pg_get_expr(d.adbin, d.adrelid), a.attidentity::text, a.attgenerated::text, "
        "CASE WHEN a.attcollation <> t.typcollation THEN co.collname END, "
        "col_description(c.oid, a.attnum) "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_type t ON t.oid = a.atttypid "
        "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "LEFT JOIN pg_collation co ON co.oid = a.attcollation "
        f"WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped "
        f"AND {_SYSTEM_SCHEMA_FILTER}"
    ):
        tables[f"{schema}.{table}"]["columns"][column] = {
            "type": type_,
            "not_null": bool(not_null),
            "default": default,
            "identity": identity or None,
            "generated": generated or None,
            "collation": collation,
            "comment": comment,
        }
    # A table's constraints only: a domain's have no conrelid, so the join drops
    # them, and the types query below reads them.
    for schema, table, name, contype, definition, comment in rows(
        "SELECT n.nspname, c.relname, k.conname, k.contype::text, pg_get_constraintdef(k.oid), "
        "obj_description(k.oid, 'pg_constraint') "
        "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {_SYSTEM_SCHEMA_FILTER}"
    ):
        tables[f"{schema}.{table}"]["constraints"][name] = {
            "type": contype,
            "definition": definition,
            "comment": comment,
        }
    for schema, table, name, definition, comment in rows(
        "SELECT n.nspname, c.relname, i.relname, pg_get_indexdef(x.indexrelid), "
        "obj_description(x.indexrelid, 'pg_class') "
        "FROM pg_index x JOIN pg_class c ON c.oid = x.indrelid "
        "JOIN pg_class i ON i.oid = x.indexrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {_SYSTEM_SCHEMA_FILTER}"
    ):
        tables[f"{schema}.{table}"]["indexes"][name] = {
            "definition": definition,
            "comment": comment,
        }
    for schema, name, kind, labels, base, not_null, default, checks in rows(
        "SELECT n.nspname, t.typname, t.typtype::text, "
        "ARRAY(SELECT e.enumlabel FROM pg_enum e WHERE e.enumtypid = t.oid "
        "ORDER BY e.enumsortorder), "
        "CASE WHEN t.typtype = 'd' THEN format_type(t.typbasetype, t.typtypmod) END, "
        "t.typnotnull, t.typdefault, "
        "ARRAY(SELECT 'CONSTRAINT ' || quote_ident(k.conname) || ' ' "
        "|| pg_get_constraintdef(k.oid) FROM pg_constraint k WHERE k.contypid = t.oid "
        "ORDER BY k.conname) "
        "FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        f"WHERE t.typtype IN ('e', 'd') AND {_SYSTEM_SCHEMA_FILTER}"
    ):
        snapshot["types"][f"{schema}.{name}"] = {
            "kind": "enum" if kind == "e" else "domain",
            "labels": list(labels),
            "base": base,
            "not_null": bool(not_null),
            "default": default,
            "constraints": list(checks),
        }
    for schema, name, type_, start, increment, minimum, maximum, cache, cycle in rows(
        "SELECT n.nspname, c.relname, format_type(s.seqtypid, NULL), s.seqstart, "
        "s.seqincrement, s.seqmin, s.seqmax, s.seqcache, s.seqcycle "
        "FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {_SYSTEM_SCHEMA_FILTER}"
    ):
        snapshot["sequences"][f"{schema}.{name}"] = {
            "type": type_,
            "start": start,
            "increment": increment,
            "min": minimum,
            "max": maximum,
            "cache": cache,
            "cycle": bool(cycle),
        }
    for schema, name, definition in rows(
        "SELECT n.nspname, c.relname, pg_get_viewdef(c.oid) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE c.relkind IN ('v', 'm') AND {_SYSTEM_SCHEMA_FILTER}"
    ):
        snapshot["views"][f"{schema}.{name}"] = definition
    for schema, name, definition in rows(
        "SELECT n.nspname, p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')', "
        "CASE WHEN p.prokind::text IN ('f', 'p', 'w') THEN pg_get_functiondef(p.oid) END "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        f"WHERE {_SYSTEM_SCHEMA_FILTER}"
    ):
        snapshot["functions"][f"{schema}.{name}"] = definition
    for schema, table, name, definition in rows(
        "SELECT n.nspname, c.relname, g.tgname, pg_get_triggerdef(g.oid) "
        "FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE NOT g.tgisinternal AND {_SYSTEM_SCHEMA_FILTER}"
    ):
        snapshot["triggers"][f"{schema}.{table}.{name}"] = definition
    return snapshot


def _column_object(table: str | None, column: str) -> str:
    return f"{table}.{column}" if table else column


def _constraint_object(constraint) -> str:
    table = constraint.table.name if constraint.table is not None else "?"
    if constraint.name:
        return f"{table}.{constraint.name}"
    columns = ", ".join(column.name for column in constraint.columns)
    return f"{table}.({columns})"


def _index_detail(index) -> str:
    expressions = ", ".join(str(expression) for expression in index.expressions)
    where = index.dialect_options["postgresql"].get("where")
    text = f"{'unique ' if index.unique else ''}on ({expressions})"
    return f"{text} where {where}" if where is not None else text


def _nullable(nullable: bool) -> str:
    return "nullable" if nullable else "NOT NULL"


def _describe(value) -> str:
    """A server default, type, or flag as short text (a DefaultClause by its SQL)."""
    arg = getattr(value, "arg", None)
    if arg is not None:
        return str(getattr(arg, "text", arg))
    return repr(value) if not isinstance(value, str) else value


# compare_metadata's verbs, in the parent's vocabulary. "add" means the model
# declares it and the chain does not build it; "remove" means the chain builds it
# and the model does not declare it.
_SIDE = {"add": "only in the model", "remove": "only after the chain"}
_MODIFY_KINDS = {
    "modify_nullable": "column-nullable",
    "modify_type": "column-type",
    "modify_default": "column-default",
    "modify_comment": "column-comment",
}


def render_metadata_diff(diff) -> list[list[str]]:
    """One compare_metadata entry as [kind, object, detail] triples.

    A list entry (alembic groups the modify_* changes of one column) yields one
    triple per change. The object is the table, `table.column`, or `table.name`
    of an index or constraint, schema-free (the parent prefixes the service).
    """
    if isinstance(diff, list):
        return [triple for entry in diff for triple in render_metadata_diff(entry)]
    verb = diff[0]
    action = verb.partition("_")[0]
    if verb in ("add_table", "remove_table"):
        return [["table", diff[1].name, _SIDE[action]]]
    if verb in ("add_column", "remove_column"):
        column = diff[3]
        return [["column", _column_object(diff[2], column.name), f"{_SIDE[action]}: {column.type}"]]
    if verb in ("add_index", "remove_index"):
        index = diff[1]
        return [
            [
                "index",
                f"{index.table.name}.{index.name}",
                f"{_SIDE[action]}: {_index_detail(index)}",
            ]
        ]
    if verb in ("add_constraint", "remove_constraint", "add_fk", "remove_fk"):
        constraint = diff[1]
        return [
            [
                "constraint",
                _constraint_object(constraint),
                f"{_SIDE[action]}: {type(constraint).__name__}",
            ]
        ]
    if verb in ("modify_nullable", "modify_type", "modify_default", "modify_comment"):
        kind = _MODIFY_KINDS[verb]
        _, _, table, column, _, chain_value, model_value = diff
        if verb == "modify_nullable":
            chain_value, model_value = _nullable(chain_value), _nullable(model_value)
        detail = f"chain {_describe(chain_value)}, model {_describe(model_value)}"
        return [[kind, _column_object(table, column), detail]]
    if verb in ("add_table_comment", "remove_table_comment"):
        return [["table-comment", diff[1].name, verb]]
    return [["unrecognized", verb, repr(diff)]]


def _compare_type(context, inspected_column, metadata_column, inspected_type, metadata_type):
    """Enums by name and set of labels; anything else by alembic's own rule.

    Alembic's default compares an Enum's construction arguments, `schema` among
    them, which a reflected type does not carry, so every enum read as changed. The
    labels' ORDER and the type's schema are compared by the catalog snapshot
    (`type-definition`), so one reordered enum is one difference, not two.
    """
    from sqlalchemy import Enum

    if isinstance(inspected_type, Enum) and isinstance(metadata_type, Enum):
        return inspected_type.name != metadata_type.name or sorted(inspected_type.enums) != sorted(
            metadata_type.enums
        )
    return None


def _compare_server_default(
    context,
    inspected_column,
    metadata_column,
    inspected_default,
    metadata_default,
    rendered_metadata_default,
):
    """`json` defaults compared as jsonb; anything else by alembic's own rule.

    Alembic compares two defaults by asking Postgres whether they are equal, and
    `json` has no equality operator, so the comparison itself raised.
    """
    from sqlalchemy import JSON, text
    from sqlalchemy.dialects.postgresql import JSONB

    column_type = metadata_column.type
    if isinstance(column_type, JSON) and not isinstance(column_type, JSONB):
        if inspected_default is None or rendered_metadata_default is None:
            return (inspected_default is None) != (rendered_metadata_default is None)
        same = context.connection.scalar(
            text(f"SELECT ({inspected_default})::jsonb = ({rendered_metadata_default})::jsonb")
        )
        return not same
    return None


def _metadata_differences(connection, metadata, schema: str) -> list[list[str]]:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    def include_name(name, type_, parent_names):
        if type_ == "schema":
            return name == schema
        if type_ == "table":
            return name != "alembic_version"
        return True

    context = MigrationContext.configure(
        connection,
        opts={
            "include_schemas": True,
            "include_name": include_name,
            "compare_type": _compare_type,
            "compare_server_default": _compare_server_default,
            "target_metadata": metadata,
        },
    )
    return [
        triple
        for diff in compare_metadata(context, metadata)
        for triple in render_metadata_diff(diff)
    ]


async def _snapshot(url: str, metadata=None, schema: str | None = None) -> dict:
    """The catalog of one database, and compare_metadata's findings when given a model."""
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            found = {"catalog": await conn.run_sync(catalog_snapshot)}
            if metadata is not None:
                found["metadata_differences"] = await conn.run_sync(
                    _metadata_differences, metadata, schema
                )
    finally:
        await engine.dispose()
    return found


async def _stamp_of(url: str, schema: str) -> list[str]:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(text(f'SELECT version_num FROM "{schema}".alembic_version'))
            return sorted(rows.scalars().all())
    finally:
        await engine.dispose()


async def _build_fresh(url: str, metadata, schema: str) -> str:
    from herd_common.schema_init import create_all_and_stamp
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        outcome = await create_all_and_stamp(
            engine, metadata, schema=schema, script_location=Path("migrations").resolve()
        )
    finally:
        await engine.dispose()
    return outcome.action.value


def _run(result: dict) -> None:
    """The steps in the module docstring. The alembic commands run outside any event
    loop: every service's env.py calls `asyncio.run` itself."""
    import logging

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from app.config import settings  # the service's own settings, DB_SCHEMA unset

    schema = settings.db_schema
    result["schema"] = schema
    if not schema:
        raise RuntimeError("the service's Settings.db_schema default is empty")
    chain_url = settings.database_url
    fresh_url = os.environ[FRESH_URL_VARIABLE]

    config = Config("alembic.ini")
    result["heads"] = sorted(ScriptDirectory.from_config(config).get_heads())

    result["step"] = "upgrade"
    command.upgrade(config, "head")
    # env.py's fileConfig set up the loggers; keep the rest of the run quiet.
    logging.disable(logging.CRITICAL)
    result["stamp"] = asyncio.run(_stamp_of(chain_url, schema))

    result["step"] = "import app.main"
    import app.main  # noqa: F401  (registers every model a booted service declares)
    from app.database import Base

    result["step"] = "create_all_and_stamp"
    result["fresh_action"] = asyncio.run(_build_fresh(fresh_url, Base.metadata, schema))

    result["step"] = "compare"
    chain = asyncio.run(_snapshot(chain_url, Base.metadata, schema))
    result["metadata_differences"] = chain["metadata_differences"]
    result["chain_catalog"] = chain["catalog"]
    result["fresh_catalog"] = asyncio.run(_snapshot(fresh_url))["catalog"]

    result["step"] = "downgrade"
    logging.disable(logging.NOTSET)
    command.downgrade(config, "base")
    logging.disable(logging.CRITICAL)
    result["downgraded_catalog"] = asyncio.run(_snapshot(chain_url))["catalog"]

    replay = os.environ.get(REPLAY_REVISION_VARIABLE)
    if replay and replay in result["heads"]:
        # Replay the revision on the FRESH database, as a fresh install made before
        # it would meet it: stamped at its parent, then upgraded to it. env.py
        # reads settings.database_url each time a command loads it.
        result["step"] = "replay"
        parent = ScriptDirectory.from_config(config).get_revision(replay).down_revision
        settings.database_url = fresh_url
        logging.disable(logging.NOTSET)
        command.stamp(config, parent, purge=True)
        command.upgrade(config, replay)
        logging.disable(logging.CRITICAL)
        result["replayed_stamp"] = asyncio.run(_stamp_of(fresh_url, schema))
        result["replayed_catalog"] = asyncio.run(_snapshot(fresh_url))["catalog"]
    elif replay:
        result["replay_skipped"] = f"{replay} is not the chain's head"
    result["step"] = "done"


def main(output_path: str) -> int:
    # Started as `python <this file>`, sys.path[0] is this file's directory; the
    # service's own directory (the current directory) must win instead.
    sys.path[0] = os.getcwd()
    result: dict = {"step": "start", "error": None}
    try:
        _run(result)
    except Exception:
        result["error"] = traceback.format_exc(limit=-8)
    Path(output_path).write_text(json.dumps(result, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
