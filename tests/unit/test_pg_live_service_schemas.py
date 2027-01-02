"""Static pin: a live-Postgres suite works in a scratch schema, or stands on a list that
says why it does not (issue #2245).

No database, no stack: this parses Python files with `ast`.

The gate runs every `*_live_pg.py` suite on the database of its own running stack, whose
background loops select from the services' schemas whoever wrote the row: the expiration
sweep, the purpose classifier, the outbox relays, the apply scheduler, the wiring retry
tick, the health scheduler. A suite that commits a row there has to choose values that
every one of those selects passes over, today and after the next one is written, and a
run that is killed leaves the row behind. `herd_common.pg_live_suite.scratch_schema`
gives a suite a schema no service reads, so nothing has to be chosen.

A suite passes with no entry in `LISTED` when, read together with the modules of its own
`tests` package that it imports (and those they import):

1. it calls `scratch_schema`;
2. no string outside a docstring, a dict's keys aside, names a service's schema: as a
   search path (the whole string is a comma-separated list of names, one of them a
   service's schema), in a `search_path` setting written as SQL, or as the qualifier of
   the table in a `FROM`, `JOIN`, `INTO`, `UPDATE`, `TABLE`, `TRUNCATE`, `COPY`, or
   `LOCK`, in any case;
3. every `create_async_engine` or `create_engine` call writes a `search_path` key inside
   its own `connect_args`, since a connection without one resolves names by the
   database's search path, which `infra/postgres/init.sql` sets to the services' schemas;
4. nothing is called on a driver module (`asyncpg.connect`, `psycopg.connect`).

Any other suite must be in `LISTED`, with a reason, under the heading that says what a
running stack can do with what it commits. An entry whose file is gone, or whose suite
would pass without it, fails too, so the list shrinks as suites move. The services'
schemas are the ones `infra/postgres/init.sql` creates and the `db_schema` defaults of
`services/*/app/config.py`.

Limits. The heading and the reason are a person's statement: the scan does not read
whether a suite commits, because the commit is often made by the product code it calls, so
a suite that only rolls back is listed too. Not seen: a schema's name put together at run
time or read from a setting or another package; an engine built in a module outside the
suite's `tests` package or by a call under another name (`from asyncpg import connect`); a
fixture of a `conftest.py`, which no suite imports, and a module in a folder under
`tests`; `SET SCHEMA '<name>'`; a qualified table that does not stand right after one of
the words of rule 2 (the second of a list, the one after a trigger's `ON`); a
`search_path` whose value is a variable holding a service's schema that no string here
names; a suite that calls `scratch_schema` and does not use it. Read conservatively
(refused though it may be sound): a string that is exactly a service schema's name for
another reason (a service's name in a log field), `connect_args` passed as a variable, and
a suite that builds its scratch schema or database itself.

The detector tests below feed these spellings to the same scan the real-tree test uses,
in both directions.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.unit.test_pg_live_dsn_source import code_strings

REPO_ROOT = Path(__file__).resolve().parents[2]

ROLLS_BACK = "commits nothing: its rows live in one transaction that is rolled back"
OWN_SCRATCH = "names the schema only to make, check, or drop a scratch schema of its own"
OWN_DATABASE = "works in databases it creates, or in no service's schema"
NOT_SELECTED = "commits rows that no background select returns"
SELECTED = "commits rows that a running stack's background select can return"

_EXECUTION = "services/execution/tests/"
_CABLING = "services/cabling/tests/"
_INVENTORY = "services/inventory/tests/"
_RESERVATIONS = "services/reservations/tests/"

LISTED: dict[str, dict[str, str]] = {
    ROLLS_BACK: {
        _CABLING + "test_fork_author_bound_live_pg.py": "the routes' commits are savepoints",
        _EXECUTION + "test_request_column_bounds_live_pg.py": "the route's commits are savepoints",
        "services/integration/tests/test_request_text_nul_live_pg.py": "a refused webhook",
        _INVENTORY + "test_driver_bounds_live_pg.py": "the routes' commits are savepoints",
        _RESERVATIONS + "test_pending_fork_prune_live_pg.py": (
            "migration 0018 on the used table; the two tests that commit use a scratch schema"
        ),
        _RESERVATIONS + "test_purpose_suggestion_reset_live_pg.py": (
            "migration 0019 on the used table"
        ),
        _RESERVATIONS + "test_reservation_ended_at_migration_live_pg.py": (
            "migration 0023 on the used table"
        ),
        "services/secrets/tests/test_request_text_nul_live_pg.py": "a refused secret",
        "services/secrets/tests/test_secret_names_live_pg.py": "it only reads",
        "services/user-profile/tests/test_request_text_nul_live_pg.py": "refused preferences",
    },
    OWN_SCRATCH: {
        _EXECUTION + "test_allocation_held_while_removal_owed_live_pg.py": "older than the helper",
        _EXECUTION + "test_driver_cache_unchecked_entries_live_pg.py": "a migration's old shape",
        _EXECUTION + "test_health_first_poll_live_pg.py": "older than the helper",
        _EXECUTION + "test_health_row_removal_live_pg.py": "older than the helper",
        _EXECUTION + "test_l2_owed_removal_keeps_its_row_live_pg.py": "older than the helper",
        _EXECUTION + "test_l2_steps_act_on_every_row_of_a_port_live_pg.py": "older than the helper",
        _EXECUTION + "test_ledger_one_live_row_per_key_live_pg.py": (
            "a migration's old shape; it reads the migrated schema's indexes"
        ),
        _EXECUTION + "test_owed_removal_survives_a_moved_join_live_pg.py": "older than the helper",
        _EXECUTION + "test_refused_join_leaves_the_batch_going_live_pg.py": "older than the helper",
        _EXECUTION + "test_route_pin_key_order_live_pg.py": "older than the helper",
        _EXECUTION + "test_route_pin_one_live_per_key_live_pg.py": (
            "a migration's old shape; it reads the migrated schema's indexes"
        ),
        _EXECUTION + "test_run_initiator_migration_live_pg.py": "a migration's old shape",
        _EXECUTION + "test_wiring_record_under_state_live_pg.py": (
            "in a scratch schema; the suite it takes its seams from names the migrated one"
        ),
        _INVENTORY + "test_apply_job_put_back_live_pg.py": "older than the helper",
        _RESERVATIONS + "test_booked_revision_live_pg.py": (
            "a scratch ledger, and cabling's process on a scratch schema of its own"
        ),
        _RESERVATIONS + "test_fork_device_set_live_pg.py": (
            "a scratch ledger, and cabling's process on a scratch schema of its own"
        ),
        _RESERVATIONS + "test_one_connection_at_a_time_live_pg.py": (
            "older than the helper; it reads that the stack's schema holds none of its rows"
        ),
    },
    OWN_DATABASE: {
        "services/common/tests/test_advisory_lock_live_pg.py": "advisory locks only, no table",
        "services/common/tests/test_migration_model_parity_live_pg.py": "two databases a chain",
        "services/common/tests/test_outbox_wake_live_pg.py": (
            "one outbox table in a throwaway schema named by the table itself"
        ),
        "services/common/tests/test_rehearsal_turns_live_pg.py": "advisory locks only, no table",
        "services/common/tests/test_schema_upgrade_on_start_live_pg.py": "a database a test",
    },
    NOT_SELECTED: {
        _CABLING + "test_connection_list_order_live_pg.py": "cables; nothing reads them on a timer",
        _CABLING + "test_topology_list_order_live_pg.py": (
            "topologies; nothing reads them on a timer"
        ),
        _CABLING + "test_topology_save_precondition_live_pg.py": (
            "topologies; nothing reads them on a timer"
        ),
        _EXECUTION + "test_an_instances_device_goes_with_its_teardown_live_pg.py": (
            "instance rows and runs; no loop selects either"
        ),
        _EXECUTION + "test_dynamic_instance_hypervisor_live_pg.py": (
            "instance rows and runs; no loop selects either"
        ),
        _EXECUTION + "test_dynamic_instance_live_rows_live_pg.py": (
            "instance rows; no loop selects them"
        ),
        _EXECUTION + "test_ledger_port_width_live_pg.py": (
            "its FAILED row has more attempts than the default retry cap"
        ),
        _EXECUTION + "test_vlan_release_cas_live_pg.py": "allocations and joins, none FAILED",
        _EXECUTION + "test_wiring_lag_sweep_live_pg.py": "wiring rows, none FAILED or frozen",
        _EXECUTION + "test_wiring_retry_due_predicate_live_pg.py": (
            "its FAILED row has more attempts than the default retry cap"
        ),
        _INVENTORY + "test_bulk_import_reasons_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_device_status_batch_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_driver_archive_races_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_dynamic_template_instance_lock_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_instance_requests_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_live_ledger_hold_live_pg.py": "no apply job and no event",
        _INVENTORY + "test_unnamed_template_fields_live_pg.py": "no apply job and no event",
        "services/notifications/tests/test_notification_title_width_live_pg.py": (
            "in-app notifications of a random user; no loop selects them"
        ),
        "services/user-profile/tests/test_preferences_concurrent_live_pg.py": (
            "one preferences row of a random user; no loop selects it"
        ),
    },
    SELECTED: {
        "services/auth/tests/test_federated_identity_live_pg.py": (
            "a seeded LDAP account, which the interval LDAP sync reads where it is turned on"
        ),
        "services/auth/tests/test_ldap_sync_service_live_pg.py": (
            "its rows are in databases of its own; on the named one it takes the sync's "
            "advisory lock, which an interval sync of the stack would find held"
        ),
        "services/auth/tests/test_oidc_flow_service_live_pg.py": (
            "a seeded LDAP account, which the interval LDAP sync reads where it is turned on"
        ),
        _CABLING + "test_backbone_races_live_pg.py": (
            "ACTIVE forks, which reservations' sweep and execution's lag sweep list"
        ),
        _CABLING + "test_fork_lines_live_pg.py": (
            "ACTIVE forks, which reservations' sweep and execution's lag sweep list"
        ),
        _CABLING + "test_fork_port_claim_race_live_pg.py": (
            "ACTIVE forks, which reservations' sweep and execution's lag sweep list"
        ),
        _CABLING + "test_fork_restore_save_race_live_pg.py": (
            "ACTIVE forks, which reservations' sweep and execution's lag sweep list"
        ),
        _CABLING + "test_l3_route_key_width_live_pg.py": (
            "ACTIVE forks, which reservations' sweep and execution's lag sweep list"
        ),
        _EXECUTION + "test_reservation_wide_allocation_check_live_pg.py": (
            "for a moment a FAILED join under the retry cap, which the retry tick selects"
        ),
        _EXECUTION + "test_vlan_join_release_race_live_pg.py": (
            "for a moment FAILED joins under the retry cap, which the retry tick selects"
        ),
        _EXECUTION + "test_wiring_ledger_key_writes_live_pg.py": (
            "for a moment FAILED rows under the retry cap, which the retry tick selects"
        ),
        _EXECUTION + "test_wiring_retry_claim_race_live_pg.py": (
            "for a moment FAILED rows under the retry cap, which the retry tick selects, and "
            "rows of frozen reservations, which its warning counts"
        ),
        _RESERVATIONS + "test_activity_ledger_live_pg.py": (
            "an ACTIVE reservation that ends in two hours: when the run is killed, the expiry "
            "reminder and the auto-complete step select it once it comes due"
        ),
    },
}

_IDENTIFIER = re.compile(r'"?[A-Za-z_$][\w$]*"?')
_ENGINE_CALLS = frozenset({"create_async_engine", "create_engine"})
_DRIVERS = frozenset({"asyncpg", "psycopg", "psycopg2"})


def service_schemas(init_sql: str, configs: list[str]) -> frozenset[str]:
    """The schemas `init.sql` creates, and every `db_schema` default of a service."""
    created = re.findall(r"(?im)^\s*create\s+schema\s+(?:if\s+not\s+exists\s+)?\"?(\w+)", init_sql)
    defaults = [
        node.value.value
        for source in configs
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "db_schema"
        and isinstance(node.value, ast.Constant)
        and node.value.value
    ]
    return frozenset(created) | frozenset(defaults)


def names_a_schema(text: str, schemas: frozenset[str]) -> bool:
    """Rule 2 for one string."""
    either = "|".join(sorted(schemas))
    parts = [part.strip() for part in text.split(",")]
    if all(_IDENTIFIER.fullmatch(part) for part in parts):
        if any(part.strip('"').lower() in schemas for part in parts):
            return True
    if re.search(rf"(?i)\bsearch_path\b['\"\s]*(?:to\b|=|,)[^;]*?(?<!\w)(?:{either})(?!\w)", text):
        return True
    return bool(
        re.search(
            rf"(?i)\b(?:from|join|into|update|table|truncate|copy|lock)\s+"
            rf"(?:if\s+exists\s+)?(?:only\s+)?\"?(?:{either})\"?\s*\.\s*\"?\w",
            text,
        )
    )


def _strings(source: str) -> list[tuple[int, str]]:
    """`code_strings` of the source without its dicts' literal keys."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            node.keys = [None if isinstance(key, ast.Constant) else key for key in node.keys]
    return code_strings(tree)


def _called(node: ast.Call) -> str | None:
    return getattr(node.func, "id", getattr(node.func, "attr", None))


def _sets_a_search_path(call: ast.Call) -> bool:
    return any(
        isinstance(node, ast.Dict)
        and any(isinstance(key, ast.Constant) and key.value == "search_path" for key in node.keys)
        for keyword in call.keywords
        if keyword.arg == "connect_args"
        for node in ast.walk(keyword.value)
    )


def _siblings(tree: ast.AST) -> set[str]:
    """The modules of its own `tests` package that a file imports."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name.split(".")[1] for a in node.names if a.name.startswith("tests."))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "tests" or (node.level and not module):
                found.update(a.name for a in node.names)
            elif module.startswith("tests."):
                found.add(module.split(".")[1])
            elif node.level:
                found.add(module.split(".")[0])
    return found


def unlisted_problems(
    source: str, schemas: frozenset[str], sibling: Callable[[str], str | None]
) -> list[str]:
    """Why this suite may not go without an entry in LISTED; empty when it may.
    `sibling` answers the source of a module of the suite's `tests` package."""
    files = {"the suite": source}
    waiting = _siblings(ast.parse(source))
    while waiting:
        name = waiting.pop()
        text = None if name in files else sibling(name)
        if text is not None:
            files[name] = text
            waiting |= _siblings(ast.parse(text))

    problems: list[str] = []
    scratch = False
    for name, text in files.items():
        tree = ast.parse(text)
        for line, value in _strings(text):
            if names_a_schema(value, schemas):
                problems.append(f"{name} line {line} names a service's schema: {value!r}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = _called(node)
            scratch = scratch or called == "scratch_schema"
            if called in _ENGINE_CALLS and not _sets_a_search_path(node):
                problems.append(f"{name} line {node.lineno} builds an engine with no search_path")
            if getattr(getattr(node.func, "value", None), "id", None) in _DRIVERS:
                problems.append(f"{name} line {node.lineno} calls the database driver itself")
    if not scratch:
        problems.append("it does not call herd_common.pg_live_suite.scratch_schema")
    return problems


SCHEMAS = service_schemas(
    (REPO_ROOT / "infra/postgres/init.sql").read_text(),
    [p.read_text() for p in sorted(REPO_ROOT.glob("services/*/app/config.py"))],
)


def _suites() -> dict[str, Path]:
    found = REPO_ROOT.glob("services/*/tests/**/*_live_pg.py")
    return {str(p.relative_to(REPO_ROOT)): p for p in sorted(found)}


def _problems(path: Path) -> list[str]:
    def sibling(name: str) -> str | None:
        module = path.parent / f"{name}.py"
        return module.read_text() if module.is_file() else None

    return unlisted_problems(path.read_text(), SCHEMAS, sibling)


def _entries() -> list[str]:
    return [suite for entries in LISTED.values() for suite in entries]


# The real tree.


def test_the_schemas_are_read():
    assert {"reservations", "execution", "inventory", "cabling", "ai_orchestrator"} <= SCHEMAS
    assert len(SCHEMAS) >= 11


def test_every_suite_works_in_a_scratch_schema_or_is_listed():
    listed = set(_entries())
    found = {suite: _problems(p) for suite, p in _suites().items() if suite not in listed}
    refused = {suite: problems for suite, problems in found.items() if problems}
    assert not refused, (
        f"{refused}\nCommit in `herd_common.pg_live_suite.scratch_schema` (reservations: "
        "tests/_scratch_ledger.py), or decide what a running stack's background selects do "
        "with the suite's rows and add it to LISTED in tests/unit/"
        "test_pg_live_service_schemas.py under that heading (docs/specs/TESTING.md)."
    )


def test_every_entry_is_needed_and_stands_once_with_a_reason():
    suites = _suites()
    entries = _entries()
    assert len(entries) == len(set(entries))
    assert [e for e in entries if e not in suites] == [], "listed, but there is no such suite"
    assert [e for e in entries if not _problems(suites[e])] == [], "these need no entry any more"
    assert all(reason.strip() for group in LISTED.values() for reason in group.values())


# The scan itself, on synthetic sources.

SOUND = '''"""A suite whose docstring names search_path=reservations and execution.outbox."""
from herd_common.pg_live_suite import pg_live_target, scratch_schema
from sqlalchemy.ext.asyncio import create_async_engine

SUBJECT = "herd.reservations.created"


async def engine():
    """FROM reservations.outbox"""
    async with scratch_schema(PG_DSN, Base.metadata, "x") as schema:
        yield create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )


async def test_x(s):
    await s.execute("SELECT reservations.id FROM reservations, outbox WHERE id = :id")
'''
SCRATCH_CALL = 'scratch_schema(PG_DSN, Base.metadata, "x")'
NO_SIBLING: Callable[[str], str | None] = lambda name: None  # noqa: E731


def _swap(old: str, new: str) -> str:
    assert old in SOUND, old
    return SOUND.replace(old, new, 1)


def test_a_suite_in_a_scratch_schema_passes():
    assert unlisted_problems(SOUND, SCHEMAS, NO_SIBLING) == []


BROKEN = {
    "the old shape: a constant search path": _swap(
        '{"search_path": schema}', '{"search_path": "reservations"}'
    ),
    "a schema constant": _swap("SUBJECT =", 'SCHEMA = "execution"\nSUBJECT ='),
    "a schema put together from literals": _swap(
        "SUBJECT =", 'SCHEMA = "reser" + "vations"\nSUBJECT ='
    ),
    "a schema that is a dict's value": _swap("SUBJECT =", 'A = {"at": "execution"}\nSUBJECT ='),
    "a search path of two": _swap("SUBJECT =", 'PATH = "reservations, public"\nSUBJECT ='),
    "a quoted search path": _swap("SUBJECT =", "PATH = '\"inventory\",public'\nSUBJECT ="),
    "a search path set in SQL": _swap("SELECT res", "SET search_path TO cabling; SELECT res"),
    "a search path set with =": _swap("SELECT res", "SET search_path = public, auth; SELECT res"),
    "an insert by qualified name": _swap("SELECT res", "INSERT INTO reservations.outbox; res"),
    "a quoted qualified name": _swap("SELECT res", 'DELETE FROM \\"execution\\".outbox; res'),
    "an update by qualified name": _swap("SELECT res", "UPDATE ONLY inventory.ports SET x; res"),
    "no scratch schema": _swap(SCRATCH_CALL, "other(PG_DSN)"),
    "a second engine with no search path": _swap(
        "SUBJECT =", "other = create_async_engine(PG_DSN)\nSUBJECT ="
    ),
    "connect_args with no search path": _swap(
        "SUBJECT =",
        'other = create_async_engine(PG_DSN, connect_args={"timeout": 3}, x="search_path")\n'
        "SUBJECT =",
    ),
    "a search path in capitals": _swap("SUBJECT =", 'PATH = "Reservations"\nSUBJECT ='),
    "a search path set with set_config": _swap(
        "SELECT res", "SELECT set_config('search_path', 'execution', false); SELECT res"
    ),
    "a connection of the driver": _swap("SUBJECT =", "c = asyncpg.connect(DSN)\nSUBJECT ="),
    "an engine through the module": _swap("SUBJECT =", "e = asyncio.create_async_engine(D)\nS ="),
}


@pytest.mark.parametrize("source", BROKEN.values(), ids=BROKEN)
def test_a_suite_that_reaches_a_service_schema_is_refused(source):
    assert unlisted_problems(source, SCHEMAS, NO_SIBLING)


HONEST = {
    "a subject and a log action": _swap(
        "SUBJECT =", 'A = "herd.execution.activity"\nB = "reservations_sweep"\nSUBJECT ='
    ),
    "a sentence that names a service": _swap(
        "SUBJECT =", 'A = "the reservations service, down"\nSUBJECT ='
    ),
    "a table of a service's name in a dict": _swap("SUBJECT =", 'A = {"secrets": 1}\nSUBJECT ='),
    "an engine on the scratch schema with a tag": _swap(
        "SUBJECT =",
        "e = create_async_engine(D, connect_args={'server_settings': "
        "{**tags, 'search_path': name}})\nSUBJECT =",
    ),
}


@pytest.mark.parametrize("source", HONEST.values(), ids=HONEST)
def test_an_honest_suite_is_not_refused(source):
    assert unlisted_problems(source, SCHEMAS, NO_SIBLING) == []


@pytest.mark.parametrize(
    "statement",
    [
        "from tests._stage import made",
        "from tests import _stage",
        "import tests._stage",
        "from ._stage import made",
    ],
)
def test_the_modules_a_suite_imports_are_read_with_it(statement):
    suite = _swap(SCRATCH_CALL, "made()").replace("SUBJECT =", f"{statement}\nSUBJECT =")
    good = f"from tests._deeper import x\n\ndef made():\n    return {SCRATCH_CALL}\n"
    deeper = {"_stage": good, "_deeper": "x = 1\n"}
    assert unlisted_problems(suite, SCHEMAS, deeper.get) == []
    deeper["_deeper"] = 'x = "reservations"\nfrom tests._stage import made\n'
    [problem] = unlisted_problems(suite, SCHEMAS, deeper.get)
    assert problem == "_deeper line 1 names a service's schema: 'reservations'"


def test_the_schemas_come_from_both_places():
    sql = "-- CREATE SCHEMA IF NOT EXISTS commented;\nCREATE SCHEMA IF NOT EXISTS one;\n"
    configs = ['class S:\n    db_schema: str = "two"\n', 'class S:\n    db_schema: str = ""\n']
    assert service_schemas(sql, configs) == {"one", "two"}
