"""Support for the migration parity suite (issue #1348): discovery, databases, diffing.

`test_migration_model_parity_live_pg.py` checks, for every service that owns an
Alembic chain, that a database built by the chain (`alembic upgrade head`, what an
upgraded install has) equals one built from the models (`create_all_and_stamp`,
what a fresh install has), and that `compare_metadata` finds nothing between the
chain and `Base.metadata`. This module holds the parts that need no service code:

- `discover_chains`: which services to check, read from the tree;
- `run_service_check`: two throwaway databases per service, the child process
  (`_migration_parity_child.py`) that does the per-service work, and the cleanup;
- `diff_catalogs` and `downgrade_leftovers`: the catalog comparison, pure functions
  over the child's snapshots;
- `ALLOWED_DIFFERENCES` and `evaluate`: the allowlist and its two failure modes, a
  difference it does not name exactly (key and detail) and an entry that matched
  nothing.

`test_migration_parity.py` pins the pure parts without a database.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

SERVICES_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = SERVICES_DIR.parent
CHILD_SCRIPT = Path(__file__).with_name("_migration_parity_child.py")
INIT_SQL = REPO_ROOT / "infra" / "postgres" / "init.sql"
FRESH_URL_VARIABLE = "MIGRATION_PARITY_FRESH_URL"
REPLAY_REVISION_VARIABLE = "MIGRATION_PARITY_REPLAY_REVISION"
CHILD_TIMEOUT_SECONDS = 600
DATABASE_PREFIX = "herd_parity_"

# A difference is (kind, object, detail); its key, what the allowlist names, is
# (service, kind, object). The object is schema-free inside the service's own schema
# (`table`, `table.column`, `table.index_name`) and schema-qualified anywhere else.
KINDS = frozenset(
    {
        "schema",
        "table",
        "table-comment",
        "table-persistence",
        "column",
        "column-type",
        "column-nullable",
        "column-default",
        "column-identity",
        "column-generated",
        "column-collation",
        "column-comment",
        "constraint",
        "constraint-definition",
        "constraint-comment",
        "index",
        "index-definition",
        "index-comment",
        "type",
        "type-definition",
        "sequence",
        "sequence-definition",
        "view",
        "view-definition",
        "function",
        "function-definition",
        "trigger",
        "trigger-definition",
        "downgrade-leftover",
        "unrecognized",
    }
)

_DOWNGRADE_KEEPS_TYPE = (
    "downgrade() of the revision that creates this enum (0001) drops its table and "
    "not the type, so a schema taken down to base keeps it and a second upgrade "
    "fails on CREATE TYPE; fixing it means editing a shipped revision, and no "
    "install runs a downgrade (issue #1348)"
)

# The detail a downgrade-leftover difference carries.
_STILL_PRESENT = "still present"

# Known differences, each one exact: keyed by (service, kind, object), the value is
# (the exact detail the difference must carry, the reason it is kept). A difference
# is waived only when its key AND its detail match; one whose key matches and whose
# detail does not (the same object, drifted another way) is reported as unexpected,
# and the entry, having matched nothing, as unused. An entry that matches no
# difference fails its service's test (a fixed drift must take its waiver with it).
ALLOWED_DIFFERENCES: dict[tuple[str, str, str], tuple[str, str]] = {
    ("reservations", "type-definition", "reservationstatus"): (
        "chain enum (PENDING, ACTIVE, COMPLETED, CANCELLED, PENDING_PROVISION, FAILED), "
        "model enum (PENDING, PENDING_PROVISION, ACTIVE, COMPLETED, CANCELLED, FAILED)",
        "label ORDER only: migration 0006 appended PENDING_PROVISION and FAILED with "
        "ALTER TYPE ... ADD VALUE, while the model lists them in lifecycle order; the "
        "same six labels on both paths. A native enum sorts in that order, so "
        "`sort_by=status` casts it to text (issue #902) and no query depends on it. "
        "Reordering an existing enum means a new type and a rewrite of every "
        "reservations row (issue #1348)",
    ),
    ("auth", "downgrade-leftover", "type role"): (_STILL_PRESENT, _DOWNGRADE_KEEPS_TYPE),
    ("inventory", "downgrade-leftover", "type devicestatus"): (
        _STILL_PRESENT,
        _DOWNGRADE_KEEPS_TYPE,
    ),
    ("inventory", "downgrade-leftover", "type topologytype"): (
        _STILL_PRESENT,
        _DOWNGRADE_KEEPS_TYPE,
    ),
    ("inventory", "downgrade-leftover", "type devicetype"): (
        _STILL_PRESENT,
        "0025 drops this unused enum and its downgrade() recreates it, for 0003's "
        "downgrade() to re-add the column it belonged to; 0001's downgrade() then "
        "drops the devices table and not the type, as for the others (issue #1348)",
    ),
    ("reservations", "downgrade-leftover", "type reservationstatus"): (
        _STILL_PRESENT,
        _DOWNGRADE_KEEPS_TYPE,
    ),
    ("reservations", "downgrade-leftover", "type topologytype"): (
        _STILL_PRESENT,
        _DOWNGRADE_KEEPS_TYPE,
    ),
}

# Revisions written to converge an upgraded schema on the models. While one is its
# chain's head, the suite also replays it on the model-built database (stamped at
# its parent, then upgraded to it) and requires that nothing changes: a fresh install
# made before the revision meets it exactly so. Once a later revision follows it the
# replay is skipped, since the model then builds a schema no install had when it
# met this one; a revision file never changes, so what was proven stays proven.
REPLAY_REVISIONS: dict[str, str] = {
    "acl": "0002",
    "ai-orchestrator": "0006",
    "auth": "0012",
    "cabling": "0014",
    "execution": "0023",
    "integration": "0004",
    "inventory": "0025",
    "notifications": "0004",
    "reservations": "0021",
    "secrets": "0002",
    "user-profile": "0002",
}


def discover_chains(services_dir: Path = SERVICES_DIR) -> list[str]:
    """Every service directory that holds an Alembic environment (`migrations/env.py`)."""
    return sorted(path.parent.parent.name for path in services_dir.glob("*/migrations/env.py"))


def chain_signals(services_dir: Path = SERVICES_DIR) -> dict[str, list[str]]:
    """Each service directory that shows ANY sign of owning database tables, and which.

    Independent of `discover_chains` on purpose: a service whose chain is laid out
    another way (no `env.py`, an `alembic.ini` pointing elsewhere), or that builds
    tables with no chain at all, shows up here and not there.
    """
    found: dict[str, list[str]] = {}
    for service_dir in sorted(p for p in services_dir.iterdir() if p.is_dir()):
        signals = []
        if (service_dir / "alembic.ini").exists():
            signals.append("alembic.ini")
        if (service_dir / "migrations").is_dir():
            signals.append("migrations/")
        app_dir = service_dir / "app"
        if app_dir.is_dir():
            sources = [p.read_text() for p in sorted(app_dir.rglob("*.py"))]
            if any("create_all_and_stamp" in source for source in sources):
                signals.append("create_all_and_stamp")
            if any("make_database(" in source for source in sources):
                signals.append("make_database")
        if signals:
            found[service_dir.name] = signals
    return found


# -- databases and the child process -------------------------------------------------


def _database_url(dsn: str, database: str) -> str:
    from sqlalchemy.engine import make_url

    return make_url(dsn).set(database=database).render_as_string(hide_password=False)


async def _create_databases(dsn: str, names: Iterable[str]) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    init_sql = INIT_SQL.read_text()
    admin = create_async_engine(dsn, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            for name in names:
                await conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
    finally:
        await admin.dispose()
    for name in names:
        engine = create_async_engine(_database_url(dsn, name))
        try:
            async with engine.connect() as conn:
                raw = await conn.get_raw_connection()
                # init.sql is several statements and a DO block: the simple query
                # protocol runs it as psql would.
                await raw.driver_connection.execute(init_sql)
        finally:
            await engine.dispose()


async def _drop_databases(dsn: str, names: Iterable[str]) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    admin = create_async_engine(dsn, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            for name in names:
                await conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.dispose()


def child_environment(
    chain_url: str, fresh_url: str, work_dir: Path, replay_revision: str | None = None
) -> dict[str, str]:
    """The child's whole environment: nothing else of this process's leaks in.

    No `DB_SCHEMA` (the child uses the service's own default), throwaway values for
    the settings every service requires, and a config file path that does not exist,
    so a config.json on the host cannot change a setting.
    """
    replay = {REPLAY_REVISION_VARIABLE: replay_revision} if replay_revision else {}
    return {
        **replay,
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", str(work_dir)),
        "DATABASE_URL": chain_url,
        FRESH_URL_VARIABLE: fresh_url,
        "SECRET_KEY": os.urandom(32).hex(),
        "INTERNAL_API_TOKEN": os.urandom(16).hex(),
        "SECRETS_KEK": base64.b64encode(os.urandom(32)).decode(),
        "HERD_CONFIG_FILE": str(work_dir / "absent-config.json"),
    }


def run_service_check(dsn: str, service: str, work_dir: Path) -> dict:
    """Create the service's two databases, run the child in its directory, drop them.

    Returns the child's JSON result, with `child_returncode` and `child_stderr_tail`
    added. The databases are named `herd_parity_<service>_<random>_chain` and
    `..._fresh` and are dropped (`WITH (FORCE)`) whatever happens.
    """
    token = uuid.uuid4().hex[:10]
    slug = service.replace("-", "_")
    chain_name = f"{DATABASE_PREFIX}{slug}_{token}_chain"
    fresh_name = f"{DATABASE_PREFIX}{slug}_{token}_fresh"
    names = (chain_name, fresh_name)
    output = work_dir / f"{slug}.json"
    try:
        asyncio.run(_create_databases(dsn, names))
        completed = subprocess.run(
            [sys.executable, str(CHILD_SCRIPT), str(output)],
            cwd=SERVICES_DIR / service,
            env=child_environment(
                _database_url(dsn, chain_name),
                _database_url(dsn, fresh_name),
                work_dir,
                REPLAY_REVISIONS.get(service),
            ),
            capture_output=True,
            text=True,
            timeout=CHILD_TIMEOUT_SECONDS,
            check=False,
        )
    finally:
        asyncio.run(_drop_databases(dsn, names))
    result = json.loads(output.read_text()) if output.exists() else {"error": "no result file"}
    result["child_returncode"] = completed.returncode
    result["child_stderr_tail"] = completed.stderr[-4000:]
    return result


# -- the comparison --------------------------------------------------------------------


def _local(qualified: str, schema: str) -> str:
    """`schema.rest` as `rest` inside the service's own schema, unchanged elsewhere."""
    prefix = f"{schema}."
    return qualified[len(prefix) :] if qualified.startswith(prefix) else qualified


def _compare_named(
    kind: str,
    chain: Mapping[str, object],
    fresh: Mapping[str, object],
    name_of,
) -> list[tuple[str, str, str]]:
    found = []
    for name in sorted(set(chain) | set(fresh)):
        if name not in fresh:
            found.append((kind, name_of(name), f"only after the chain: {chain[name]}"))
        elif name not in chain:
            found.append((kind, name_of(name), f"only in the model: {fresh[name]}"))
        elif chain[name] != fresh[name]:
            found.append(
                (f"{kind}-definition", name_of(name), f"chain {chain[name]}, model {fresh[name]}")
            )
    return found


def _compare_comments(
    kind: str,
    chain: Mapping[str, Mapping],
    fresh: Mapping[str, Mapping],
    name_of,
) -> list[tuple[str, str, str]]:
    """The comment of each object both sides hold (one side only is reported elsewhere)."""
    return [
        (kind, name_of(name), f"chain {chain[name]['comment']!r}, model {fresh[name]['comment']!r}")
        for name in sorted(set(chain) & set(fresh))
        if chain[name]["comment"] != fresh[name]["comment"]
    ]


def _nullability(not_null: bool) -> str:
    return "NOT NULL" if not_null else "nullable"


_PERSISTENCE = {"p": "permanent", "u": "unlogged", "t": "temporary"}


def _describe_type(entry: Mapping) -> str:
    """An enum by its labels in order; a domain by base type, NOT NULL, default, and
    its constraints by name and definition."""
    if entry["kind"] == "enum":
        return f"enum ({', '.join(entry['labels'])})"
    parts = [f"domain over {entry['base']}"]
    if entry["not_null"]:
        parts.append("NOT NULL")
    if entry["default"] is not None:
        parts.append(f"DEFAULT {entry['default']}")
    parts += entry["constraints"]
    return " ".join(parts)


def _describe_sequence(entry: Mapping) -> str:
    return (
        f"{entry['type']} start {entry['start']} increment {entry['increment']} "
        f"min {entry['min']} max {entry['max']} cache {entry['cache']} "
        f"{'cycle' if entry['cycle'] else 'no cycle'}"
    )


_COLUMN_FIELDS = (
    ("type", "column-type"),
    ("not_null", "column-nullable"),
    ("default", "column-default"),
    ("identity", "column-identity"),
    ("generated", "column-generated"),
    ("collation", "column-collation"),
    ("comment", "column-comment"),
)


def diff_catalogs(chain: Mapping, fresh: Mapping, schema: str) -> list[tuple[str, str, str]]:
    """Every difference between a chain-built and a model-built catalog snapshot.

    Both snapshots come from `_migration_parity_child.catalog_snapshot`. Objects are
    matched by name; column order is not compared (see that function).
    """
    found: list[tuple[str, str, str]] = []

    def local(name: str) -> str:
        return _local(name, schema)

    for name in sorted(set(chain["schemas"]) ^ set(fresh["schemas"])):
        side = "only after the chain" if name in chain["schemas"] else "only in the model"
        found.append(("schema", name, side))

    chain_tables, fresh_tables = chain["tables"], fresh["tables"]
    for table in sorted(set(chain_tables) | set(fresh_tables)):
        if table not in fresh_tables:
            found.append(("table", local(table), "only after the chain"))
            continue
        if table not in chain_tables:
            found.append(("table", local(table), "only in the model"))
            continue
        ours, theirs = chain_tables[table], fresh_tables[table]
        if ours["comment"] != theirs["comment"]:
            found.append(
                (
                    "table-comment",
                    local(table),
                    f"chain {ours['comment']!r}, model {theirs['comment']!r}",
                )
            )
        if ours["persistence"] != theirs["persistence"]:
            found.append(
                (
                    "table-persistence",
                    local(table),
                    f"chain {_PERSISTENCE.get(ours['persistence'], ours['persistence'])!r}, "
                    f"model {_PERSISTENCE.get(theirs['persistence'], theirs['persistence'])!r}",
                )
            )
        for column in sorted(set(ours["columns"]) | set(theirs["columns"])):
            obj = f"{local(table)}.{column}"
            if column not in theirs["columns"]:
                found.append(
                    ("column", obj, f"only after the chain: {ours['columns'][column]['type']}")
                )
                continue
            if column not in ours["columns"]:
                found.append(
                    ("column", obj, f"only in the model: {theirs['columns'][column]['type']}")
                )
                continue
            for field, kind in _COLUMN_FIELDS:
                a, b = ours["columns"][column][field], theirs["columns"][column][field]
                if a != b:
                    if field == "not_null":
                        a, b = _nullability(a), _nullability(b)
                    found.append((kind, obj, f"chain {a!r}, model {b!r}"))

        def name_of(n, t=table):
            return f"{local(t)}.{n}"

        found += _compare_named(
            "constraint",
            {n: f"{c['type']} {c['definition']}" for n, c in ours["constraints"].items()},
            {n: f"{c['type']} {c['definition']}" for n, c in theirs["constraints"].items()},
            name_of,
        )
        found += _compare_comments(
            "constraint-comment", ours["constraints"], theirs["constraints"], name_of
        )
        found += _compare_named(
            "index",
            {n: i["definition"] for n, i in ours["indexes"].items()},
            {n: i["definition"] for n, i in theirs["indexes"].items()},
            name_of,
        )
        found += _compare_comments("index-comment", ours["indexes"], theirs["indexes"], name_of)

    found += _compare_named(
        "type",
        {n: _describe_type(t) for n, t in chain["types"].items()},
        {n: _describe_type(t) for n, t in fresh["types"].items()},
        local,
    )
    found += _compare_named(
        "sequence",
        {n: _describe_sequence(s) for n, s in chain["sequences"].items()},
        {n: _describe_sequence(s) for n, s in fresh["sequences"].items()},
        local,
    )
    for section, kind in (
        ("views", "view"),
        ("functions", "function"),
        ("triggers", "trigger"),
    ):
        found += _compare_named(kind, chain[section], fresh[section], local)
    return found


def downgrade_leftovers(catalog: Mapping, schema: str) -> list[tuple[str, str, str]]:
    """What `alembic downgrade base` left behind: anything but the version table."""
    found = []
    for table in sorted(catalog["tables"]):
        if table != f"{schema}.alembic_version":
            found.append(("downgrade-leftover", f"table {_local(table, schema)}", _STILL_PRESENT))
    for section, label in (
        ("types", "type"),
        ("sequences", "sequence"),
        ("views", "view"),
        ("functions", "function"),
        ("triggers", "trigger"),
    ):
        for name in sorted(catalog[section]):
            found.append(("downgrade-leftover", f"{label} {_local(name, schema)}", _STILL_PRESENT))
    return found


def differences_of(result: Mapping) -> list[tuple[str, str, str]]:
    """Every difference one child result reports, merged by (kind, object)."""
    schema = result["schema"]
    merged: dict[tuple[str, str], str] = {}
    sources = [tuple(t) for t in result["metadata_differences"]]
    sources += diff_catalogs(result["chain_catalog"], result["fresh_catalog"], schema)
    sources += downgrade_leftovers(result["downgraded_catalog"], schema)
    for kind, obj, detail in sources:
        key = (kind, obj)
        merged[key] = (
            f"{merged[key]}; {detail}" if key in merged and detail not in merged[key] else detail
        )
    return [(kind, obj, detail) for (kind, obj), detail in sorted(merged.items())]


def evaluate(
    service: str,
    differences: Iterable[tuple[str, str, str]],
    allowed: Mapping[tuple[str, str, str], tuple[str, str]] = ALLOWED_DIFFERENCES,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """(differences the allowlist does not waive, the service's entries that matched none).

    A difference is waived only by an entry with its key whose expected detail equals
    its detail; an entry is used only by such a difference. So a difference whose key
    has an entry but whose detail differs is reported twice over: as unexpected, and
    its entry as unused.
    """
    differences = list(differences)
    waived = {
        (service, kind, obj)
        for kind, obj, detail in differences
        if (service, kind, obj) in allowed and allowed[(service, kind, obj)][0] == detail
    }
    unexpected = [d for d in differences if (service, d[0], d[1]) not in waived]
    stale = sorted(key for key in allowed if key[0] == service and key not in waived)
    return unexpected, stale


def failure_report(
    service: str,
    unexpected: list[tuple[str, str, str]],
    stale: list[tuple[str, str, str]],
    allowed: Mapping[tuple[str, str, str], tuple[str, str]] = ALLOWED_DIFFERENCES,
) -> str:
    lines = []
    if unexpected:
        lines.append(
            f"{service}: {len(unexpected)} difference(s) between the migration chain and the "
            "models that ALLOWED_DIFFERENCES does not waive (no entry with that key and detail):"
        )
        lines += [
            f"  ({service!r}, {kind!r}, {obj!r}): {detail}" for kind, obj, detail in unexpected
        ]
    if stale:
        lines.append(
            f"{service}: ALLOWED_DIFFERENCES entries that matched no difference (the drift is "
            "gone, so remove the entry, or its detail changed, so read it against the "
            "difference above with the same key):"
        )
        lines += [f"  {key!r}: expected {allowed[key][0]}" for key in stale]
    return "\n".join(lines)
