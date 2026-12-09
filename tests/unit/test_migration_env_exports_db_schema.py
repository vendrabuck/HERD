"""Static pin: every migration chain exports DB_SCHEMA before its revisions load, and
every revision reads it in one shape (issue #1830).

Every revision file reads its schema from the process environment when Alembic loads it
(`_schema = os.environ.get("DB_SCHEMA") or None`; the one exception is listed in
`READ_EXCEPTIONS`), while `env.py` and the models take it from `Settings.db_schema`. A
command that runs `env.py` loads the revision files only once `env.py` calls
`context.run_migrations()`, so each `env.py` calls
`herd_common.schema_init.export_db_schema(settings.db_schema)` at its top level before
that: with the variable unset, the revisions then use the service's own schema, and a
set value is left as it is (the helper's own tests in
`services/common/tests/test_schema_upgrade_on_start.py` pin that half).

What is checked, on each `services/*/migrations/env.py` (Python AST only):

- the chains are DERIVED: every `services/*/migrations` directory must hold an `env.py`,
  and there are eleven (the count the docs name, as in `test_schema_upgrade_wiring.py`);
- the module has exactly one call of `export_db_schema`, and it is a statement of the
  module's top level (not inside a function, `if`, `try`, or `with`). The helper is
  recognized as the name `from herd_common.schema_init import export_db_schema` binds
  (any alias), or as `<module>.export_db_schema` where `<module>` is bound by
  `import herd_common.schema_init as <module>` or `from herd_common import schema_init`
  (any alias), or as the spelled-out `herd_common.schema_init.export_db_schema`;
- the call has exactly one argument, `<settings>.db_schema`, given positionally or by
  the helper's own parameter name (`db_schema=`), where `<settings>` is the name
  `from app.config import settings` binds (any alias). Any other keyword, a second
  argument, `*` or `**`, and `.db_schema` of a name bound any other way (another
  module's `settings` included) are reported;
- each name bound to the helper, to its module (by the imports above), or to settings
  is bound exactly once in the module. A second binding of the name anywhere, at any
  depth and in any scope, is reported: a `def` or `class` of that name, an import, any
  assignment target (`=`, `+=`, an annotation, `for`, `with ... as`, `:=`, and a
  comprehension variable), a parameter (of a lambda too), `except ... as`, a `match`
  capture, and a `del`;
- that statement comes before the first top-level statement that runs the migrations or
  loads a revision file. A top-level statement counts as one when, outside the bodies of
  the functions, lambdas, and classes it defines, it calls a function or method named
  `run_migrations`, `walk_revisions`, `get_revision`, `get_revisions`, `get_heads`,
  `get_current_head`, `iterate_revisions`, `load_python_file`, `load_module_py`, or
  `import_module`, names `ScriptDirectory`, imports a module whose dotted path has a
  `versions` part, or names a module-level function that does one of those itself or
  names such a function (followed to a fixed point, in any order of definition). An
  `env.py` in which no top-level statement counts is reported: the check cannot place
  the export before a run it cannot find;
- nothing else in the module names the variable: no string constant `"DB_SCHEMA"`, no
  keyword argument `DB_SCHEMA=`, and no name or attribute `DB_SCHEMA_VARIABLE`. So an
  `env.py` that sets it itself (`os.environ["DB_SCHEMA"] = ...`, which replaces a set
  value, or `os.environ.setdefault(...)`, a copy of the helper) or reads it is reported.

And on each `services/*/migrations/versions/*.py`, every Python file there:

- the module has exactly one top-level statement that equals, as an AST (so layout,
  parentheses, and comments aside), `_schema = os.environ.get("DB_SCHEMA") or None`,
  and the string `"DB_SCHEMA"` appears in it exactly once, so a second read, a read
  with a default, or a read inside a function is reported. A file named in
  `READ_EXCEPTIONS` is held to the statement its entry records instead, and the entry
  fails as stale once its file is gone or reads in the common shape;
- every chain has at least one revision file.

The detector tests at the bottom feed each check broken sources that must be reported,
with the message each must produce, and honest reshapings that must pass.

Limits. Not seen: whether the top-level call is reached at run time (an earlier
`sys.exit`, or an exception); what `settings.db_schema` holds at run time, including a
change made before the call by an attribute assignment (`settings.db_schema = ...`,
which binds no name) or by another module; a rebinding the AST does not show
(`from x import *`, `globals()`, `exec`, `setattr` on the module); a variable name built
at run time (`"DB_" + "SCHEMA"`) or reached through another module; a run started
through a call this list does not name (an alias of `context.run_migrations` bound to
another name, or `getattr`). Reported, not accepted, though it may be honest: a call of
the helper inside a function even when that function runs before the revisions load,
and settings reached other than through `from app.config import settings`
(`import app.config`). For the revision files, not seen: what a revision does with
`_schema` (a schema spelled out elsewhere in the file, or `_schema` left unused), so a
revision that needs no schema still carries the statement, as all of them do today.
`herd_common.schema_init.create_all_and_stamp` makes the same call before it reads the
chain; its behavior is pinned there, not here.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
HELPER = "export_db_schema"
HELPER_MODULE = "herd_common.schema_init"
SETTINGS_MODULE = "app.config"
VARIABLE = "DB_SCHEMA"
VARIABLE_CONSTANT = "DB_SCHEMA_VARIABLE"
RUN_CALLS = frozenset(
    {
        "run_migrations",
        "walk_revisions",
        "get_revision",
        "get_revisions",
        "get_heads",
        "get_current_head",
        "iterate_revisions",
        "load_python_file",
        "load_module_py",
        "import_module",
    }
)
EXPECTED_CHAINS = 11
COMMON_READ = '_schema = os.environ.get("DB_SCHEMA") or None'
# Revision files held to another read of DB_SCHEMA: path from the repository root to
# (the statement it holds, why). A shipped revision is never edited.
READ_EXCEPTIONS = {
    "services/inventory/migrations/versions/0006_add_device_name_unique.py": (
        '_schema = os.getenv("DB_SCHEMA", "inventory")',
        "shipped before the common shape. Unset, it reads `inventory`, the default of "
        "inventory's Settings.db_schema; set (by the export too), it reads the value as "
        "it is, where the others read an empty value as None",
    ),
}


def chain_env_files(services_dir: Path = SERVICES_DIR) -> dict[str, Path | None]:
    """Each service's `migrations` directory to its env.py (None when it has none)."""
    found: dict[str, Path | None] = {}
    for migrations in sorted(services_dir.glob("*/migrations")):
        if migrations.is_dir():
            env = migrations / "env.py"
            found[migrations.parent.name] = env if env.is_file() else None
    return found


def _bindings(tree: ast.Module) -> tuple[set[str], set[str], set[str]]:
    """(names bound to the helper, names bound to its module, names bound to settings)."""
    helpers, modules, settings = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                bound = alias.asname or alias.name
                if node.module == HELPER_MODULE and alias.name == HELPER:
                    helpers.add(bound)
                elif node.module == "herd_common" and alias.name == "schema_init":
                    modules.add(bound)
                elif node.module == SETTINGS_MODULE and alias.name == "settings":
                    settings.add(bound)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == HELPER_MODULE and alias.asname:
                    modules.add(alias.asname)
    return helpers, modules, settings


def _binding_lines(tree: ast.Module) -> dict[str, list[int]]:
    """Every name the module binds, anywhere, to the lines that bind it."""
    lines: dict[str, list[int]] = {}

    def bind(name: str | None, node: ast.AST) -> None:
        if name and name != "*":
            lines.setdefault(name, []).append(node.lineno)

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bind(node.name, node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bind(alias.asname or alias.name.split(".")[0], node)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bind(alias.asname or alias.name, node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            bind(node.id, node)
        elif isinstance(node, ast.arg):
            bind(node.arg, node)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
            bind(node.name, node)
        elif isinstance(node, ast.MatchMapping):
            bind(node.rest, node)
    return lines


def _is_helper(func: ast.expr, helpers: set[str], modules: set[str]) -> bool:
    if isinstance(func, ast.Name):
        return func.id in helpers
    if isinstance(func, ast.Attribute) and func.attr == HELPER:
        owner = ast.unparse(func.value)
        return owner in modules or owner == HELPER_MODULE
    return False


def _outside_definitions(node: ast.AST):
    """Every node under `node`, not descending into function, lambda, or class bodies."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        yield child
        yield from _outside_definitions(child)


def _runs_directly(nodes) -> set[str] | bool:
    """True when the nodes run migrations or load a revision; else the names they use."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called in RUN_CALLS:
                return True
        if isinstance(node, ast.Name):
            if node.id == "ScriptDirectory":
                return True
            names.add(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "ScriptDirectory":
            return True
        if isinstance(node, ast.Import) and any(
            "versions" in alias.name.split(".") for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (
            "versions" in (node.module or "").split(".")
            or any(alias.name == "versions" for alias in node.names)
        ):
            return True
    return names


def _running_functions(tree: ast.Module) -> set[str]:
    """Module-level functions that run migrations, directly or through one another."""
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    used: dict[str, set[str]] = {}
    running: set[str] = set()
    for name, node in functions.items():
        found = _runs_directly(ast.walk(node))
        if found is True:
            running.add(name)
        else:
            used[name] = found
    changed = True
    while changed:
        changed = False
        for name, names in used.items():
            if name not in running and names & running:
                running.add(name)
                changed = True
    return running


def _statement_runs(statement: ast.stmt, running: set[str]) -> bool:
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return False
    found = _runs_directly([statement, *_outside_definitions(statement)])
    return found is True or bool(found & running)


def _names_the_variable(tree: ast.Module) -> list[str]:
    seen = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == VARIABLE:
            seen.append(f'the string "{VARIABLE}" (line {node.lineno})')
        elif isinstance(node, ast.keyword) and node.arg == VARIABLE:
            seen.append(f"the keyword {VARIABLE}= (line {node.lineno})")
        elif (isinstance(node, ast.Name) and node.id == VARIABLE_CONSTANT) or (
            isinstance(node, ast.Attribute) and node.attr == VARIABLE_CONSTANT
        ):
            seen.append(f"{VARIABLE_CONSTANT} (line {node.lineno})")
    return seen


def env_py_problems(name: str, source: str) -> list[str]:
    tree = ast.parse(source)
    helpers, modules, settings = _bindings(tree)
    prefix = f"service {name}: migrations/env.py"
    problems = [
        f"{prefix} names {VARIABLE} itself, with {what}; only {HELPER} may set it"
        for what in _names_the_variable(tree)
    ]
    bound = _binding_lines(tree)
    for name in sorted(helpers | modules | settings):
        where = sorted(bound.get(name, []))
        if len(where) > 1:
            problems.append(
                f"{prefix} binds {name} {len(where)} times (lines "
                f"{', '.join(map(str, where))}), expected once: only its import may bind it"
            )
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_helper(node.func, helpers, modules)
    ]
    if len(calls) != 1:
        return [*problems, f"{prefix} calls {HELPER} {len(calls)} times, expected once"]
    call = calls[0]
    top = [
        index
        for index, statement in enumerate(tree.body)
        if isinstance(statement, ast.Expr) and statement.value is call
    ]
    if not top:
        problems.append(f"{prefix} calls {HELPER} inside a block, not at its top level")
    arguments = [*call.args, *(k.value for k in call.keywords if k.arg == "db_schema")]
    expected = {f"{bound}.db_schema" for bound in settings}
    if (
        len(call.args) + len(call.keywords) != 1
        or len(arguments) != 1
        or ast.unparse(arguments[0]) not in expected
    ):
        shown = ", ".join(ast.unparse(a) for a in [*call.args, *call.keywords])
        problems.append(
            f"{prefix} calls {HELPER}({shown}), expected settings.db_schema, with settings "
            f"imported from {SETTINGS_MODULE}"
        )
    running = _running_functions(tree)
    runs = [i for i, statement in enumerate(tree.body) if _statement_runs(statement, running)]
    if not runs:
        problems.append(f"{prefix}: no top-level statement runs the migrations that the check sees")
    elif top and top[0] > runs[0]:
        problems.append(
            f"{prefix} calls {HELPER} on line {tree.body[top[0]].lineno}, after line "
            f"{tree.body[runs[0]].lineno} runs the migrations or loads a revision"
        )
    return problems


def revision_files(services_dir: Path = SERVICES_DIR) -> list[Path]:
    return sorted(services_dir.glob("*/migrations/versions/*.py"))


def chains_without_revisions(services_dir: Path = SERVICES_DIR) -> list[str]:
    with_revisions = {path.parents[2].name for path in revision_files(services_dir)}
    return sorted(set(chain_env_files(services_dir)) - with_revisions)


def revision_read_problems(relative: str, source: str, expected: str = COMMON_READ) -> list[str]:
    """What is wrong with how one revision file reads DB_SCHEMA, held to `expected`."""
    tree = ast.parse(source)
    wanted = ast.dump(ast.parse(expected).body[0])
    reads = sum(ast.dump(statement) == wanted for statement in tree.body)
    named = sum(
        isinstance(node, ast.Constant) and node.value == VARIABLE for node in ast.walk(tree)
    )
    problems = []
    if reads != 1:
        problems.append(
            f"{relative}: holds `{expected}` at its top level {reads} times, expected once"
        )
    if named != 1:
        problems.append(
            f'{relative}: names "{VARIABLE}" {named} times, expected once, in that statement'
        )
    return problems


def stale_read_exceptions(
    exceptions: dict[str, tuple[str, str]] = READ_EXCEPTIONS, root: Path = REPO_ROOT
) -> list[str]:
    """Entries whose file is gone or reads DB_SCHEMA in the common shape."""
    stale = []
    for relative in sorted(exceptions):
        path = root / relative
        if not path.is_file():
            stale.append(f"{relative}: no such revision file")
        elif not revision_read_problems(relative, path.read_text()):
            stale.append(f"{relative}: reads DB_SCHEMA in the common shape now")
    return stale


# -- The real tree --------------------------------------------------------------------


def test_every_migration_chain_has_an_env_py_and_there_are_eleven():
    chains = chain_env_files()
    missing = sorted(name for name, env in chains.items() if env is None)
    assert not missing, f"a migrations directory without an env.py: {missing}"
    assert len(chains) == EXPECTED_CHAINS, (
        f"{len(chains)} migration chains ({sorted(chains)}), the docs name eleven: a "
        "service added or removed needs the env.py list in OPS-SCHEMA-16 (Enforced in) "
        "and this number updated"
    )


def test_every_env_py_exports_db_schema_from_settings_before_the_revisions_load():
    problems = []
    for name, env in sorted(chain_env_files().items()):
        if env is not None:
            problems += env_py_problems(name, env.read_text())
    assert not problems, "\n".join(problems)


def test_every_revision_reads_db_schema_in_the_common_shape():
    assert not chains_without_revisions(), (
        f"chains without a revision file: {chains_without_revisions()}"
    )
    problems = []
    for path in revision_files():
        relative = path.relative_to(REPO_ROOT).as_posix()
        expected = READ_EXCEPTIONS.get(relative, (COMMON_READ,))[0]
        problems += revision_read_problems(relative, path.read_text(), expected)
    assert not problems, "\n".join(problems)


def test_every_read_exception_is_a_revision_that_still_needs_it():
    stale = stale_read_exceptions()
    assert not stale, "stale READ_EXCEPTIONS entries:\n" + "\n".join(stale)
    assert all(reason for _statement, reason in READ_EXCEPTIONS.values())


# -- The detector, in both directions -------------------------------------------------

_GOOD = """
import asyncio

from alembic import context
from app.config import settings
from herd_common.schema_init import alembic_config_value, export_db_schema

export_db_schema(settings.db_schema)

config = context.config
config.set_main_option("sqlalchemy.url", alembic_config_value(settings.database_url))


def run_migrations_offline():
    context.configure(url="x", version_table_schema=settings.db_schema)
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(connection=connection, version_table_schema=settings.db_schema)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)


def run_migrations_online():
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
"""

_EXPORT = "export_db_schema(settings.db_schema)\n"
_RUN = """if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
"""


def test_the_detector_accepts_the_real_shape_and_honest_reshapings():
    assert env_py_problems("acl", _GOOD) == []
    honest = {
        "keyword argument": _GOOD.replace(
            _EXPORT, "export_db_schema(db_schema=settings.db_schema)\n"
        ),
        "helper alias": _GOOD.replace(
            "alembic_config_value, export_db_schema",
            "alembic_config_value, export_db_schema as set_schema",
        ).replace(_EXPORT, "set_schema(settings.db_schema)\n"),
        "module alias": _GOOD.replace(
            "from herd_common.schema_init import alembic_config_value, export_db_schema",
            "from herd_common import schema_init\n"
            "from herd_common.schema_init import alembic_config_value",
        ).replace(_EXPORT, "schema_init.export_db_schema(settings.db_schema)\n"),
        "spelled-out module": _GOOD.replace(
            "from herd_common.schema_init import alembic_config_value, export_db_schema",
            "import herd_common.schema_init\n"
            "from herd_common.schema_init import alembic_config_value",
        ).replace(_EXPORT, "herd_common.schema_init.export_db_schema(settings.db_schema)\n"),
        "settings alias": _GOOD.replace(
            "from app.config import settings", "from app.config import settings as cfg"
        ).replace(_EXPORT, "export_db_schema(cfg.db_schema)\n"),
        "moved later, still before the run": _GOOD.replace(_EXPORT, "").replace(
            _RUN, _EXPORT + _RUN
        ),
        "online only": _GOOD.replace(_RUN, "run_migrations_online()\n"),
        "run written inline": _GOOD.replace(
            _RUN,
            "with context.begin_transaction():\n    context.run_migrations()\n",
        ),
        "a comment and a blank line": _GOOD.replace(_EXPORT, f"# the schema\n\n{_EXPORT}"),
        "a lambda that would run, defined before the export": _GOOD.replace(
            _EXPORT, "later = lambda: context.run_migrations()\n" + _EXPORT
        ),
        "settings read again, not bound again": _GOOD.replace(
            _EXPORT, _EXPORT + "url = settings.database_url\n"
        ),
    }
    for label, source in honest.items():
        assert env_py_problems("acl", source) == [], label


def test_the_detector_reports_each_broken_env_py():
    broken = {
        "missing": _GOOD.replace(_EXPORT, ""),
        "after the run": _GOOD.replace(_EXPORT, "") + _EXPORT,
        "after loading a revision": _GOOD.replace(_EXPORT, "").replace(
            "config = context.config\n",
            "from migrations.versions import first  # noqa\n"
            + _EXPORT
            + "config = context.config\n",
        ),
        "after a script directory read": _GOOD.replace(_EXPORT, "").replace(
            "config = context.config\n",
            "config = context.config\nheads = context.script.get_heads()\n" + _EXPORT,
        ),
        "inside the run function": _GOOD.replace(_EXPORT, "").replace(
            "def run_migrations_online():\n",
            "def run_migrations_online():\n    export_db_schema(settings.db_schema)\n",
        ),
        "in a top-level block": _GOOD.replace(_EXPORT, "if settings.db_schema:\n    " + _EXPORT),
        "a literal schema": _GOOD.replace(_EXPORT, 'export_db_schema("acl")\n'),
        "another setting": _GOOD.replace(_EXPORT, "export_db_schema(settings.database_url)\n"),
        "an environment read": _GOOD.replace(
            _EXPORT, 'export_db_schema(os.environ.get("DB_SCHEMA", "acl"))\n'
        ),
        "two calls": _GOOD.replace(_EXPORT, _EXPORT + _EXPORT),
        "set unconditionally instead": _GOOD.replace(
            _EXPORT, 'os.environ["DB_SCHEMA"] = settings.db_schema\n'
        ),
        "set unconditionally as well": _GOOD.replace(
            _EXPORT, _EXPORT + 'os.environ["DB_SCHEMA"] = settings.db_schema\n'
        ),
        "a copy of the helper": _GOOD.replace(
            _EXPORT, 'os.environ.setdefault("DB_SCHEMA", settings.db_schema)\n'
        ),
        "set through the constant": _GOOD.replace(
            _EXPORT, _EXPORT + "os.environ[schema_init.DB_SCHEMA_VARIABLE] = 'acl'\n"
        ),
        "set through update": _GOOD.replace(
            _EXPORT, _EXPORT + "os.environ.update(DB_SCHEMA=settings.db_schema)\n"
        ),
        "a version table from the variable": _GOOD.replace(
            "version_table_schema=settings.db_schema)\n    with context.begin_transaction():\n"
            "        context.run_migrations()\n\n\nasync",
            'version_table_schema=os.environ["DB_SCHEMA"])\n'
            "    with context.begin_transaction():\n"
            "        context.run_migrations()\n\n\nasync",
        ),
        "a helper of another module": _GOOD.replace(
            "from herd_common.schema_init import alembic_config_value, export_db_schema",
            "from herd_common.schema_init import alembic_config_value\n"
            "from somewhere import export_db_schema",
        ),
        "no run the check can see": _GOOD.replace(_RUN, "main()\n"),
    }
    for label, source in broken.items():
        assert source != _GOOD, label
        assert env_py_problems("acl", source), label


def test_the_detector_names_what_it_found():
    assert env_py_problems("acl", _GOOD.replace(_EXPORT, "")) == [
        "service acl: migrations/env.py calls export_db_schema 0 times, expected once"
    ]
    late = _GOOD.replace(_EXPORT, "") + _EXPORT
    assert env_py_problems("acl", late) == [
        f"service acl: migrations/env.py calls export_db_schema on line {late.count(chr(10))}, "
        f"after line {late.splitlines().index('if context.is_offline_mode():') + 1} runs the "
        "migrations or loads a revision"
    ]
    assert env_py_problems("acl", _GOOD.replace(_EXPORT, 'export_db_schema("acl")\n')) == [
        "service acl: migrations/env.py calls export_db_schema('acl'), expected "
        "settings.db_schema, with settings imported from app.config"
    ]


def test_the_derivation_sees_a_chain_without_an_env_py(tmp_path):
    (tmp_path / "newsvc" / "migrations" / "versions").mkdir(parents=True)
    (tmp_path / "oldsvc" / "migrations").mkdir(parents=True)
    (tmp_path / "oldsvc" / "migrations" / "env.py").write_text(_GOOD)
    (tmp_path / "config" / "app").mkdir(parents=True)
    assert chain_env_files(tmp_path) == {
        "newsvc": None,
        "oldsvc": tmp_path / "oldsvc" / "migrations" / "env.py",
    }
    assert chains_without_revisions(tmp_path) == ["newsvc", "oldsvc"]
    (tmp_path / "newsvc" / "migrations" / "versions" / "0001_first.py").write_text(_REVISION)
    assert chains_without_revisions(tmp_path) == ["oldsvc"]


def _line(source: str, text: str) -> int:
    return source.splitlines().index(text) + 1


_REVERSED = """
import asyncio

from alembic import context
from app.config import settings
from herd_common.schema_init import alembic_config_value, export_db_schema

config = context.config
config.set_main_option("sqlalchemy.url", alembic_config_value(settings.database_url))


def run_migrations_online():
    asyncio.run(run_async_migrations())


async def run_async_migrations():
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)


def do_run_migrations(connection):
    context.configure(connection=connection, version_table_schema=settings.db_schema)
    with context.begin_transaction():
        context.run_migrations()


run_migrations_online()
export_db_schema(settings.db_schema)
"""


def test_the_detector_names_each_shape_it_reports():
    prefix = "service acl: migrations/env.py"
    wrong = ", expected settings.db_schema, with settings imported from app.config"
    script = (
        _GOOD.replace(
            "from alembic import context\n",
            "from alembic import context\nfrom alembic.script import ScriptDirectory\n",
        )
        .replace(_EXPORT, "")
        .replace(
            "config = context.config\n",
            "config = context.config\nscript = ScriptDirectory.from_config(config)\n" + _EXPORT,
        )
    )
    cases = {
        "settings of another module's object": (
            _GOOD.replace(
                "from app.config import settings\n",
                "from app.config import settings\nfrom app.other_config import other\n",
            ).replace(_EXPORT, "export_db_schema(other.db_schema)\n"),
            [f"{prefix} calls export_db_schema(other.db_schema){wrong}"],
        ),
        "settings imported from another module": (
            _GOOD.replace("from app.config import settings", "from app.other import settings"),
            [f"{prefix} calls export_db_schema(settings.db_schema){wrong}"],
        ),
        "an extra positional argument": (
            _GOOD.replace(_EXPORT, "export_db_schema(settings.db_schema, 1)\n"),
            [f"{prefix} calls export_db_schema(settings.db_schema, 1){wrong}"],
        ),
        "another keyword name": (
            _GOOD.replace(_EXPORT, "export_db_schema(schema=settings.db_schema)\n"),
            [f"{prefix} calls export_db_schema(schema=settings.db_schema){wrong}"],
        ),
        "a script directory built before the export": (
            script,
            [
                f"{prefix} calls export_db_schema on line "
                f"{_line(script, _EXPORT.strip())}, after line "
                f"{_line(script, 'script = ScriptDirectory.from_config(config)')} runs the "
                "migrations or loads a revision"
            ],
        ),
        "run functions defined in reverse order, the export after the run": (
            _REVERSED,
            [
                f"{prefix} calls export_db_schema on line "
                f"{_line(_REVERSED, _EXPORT.strip())}, after line "
                f"{_line(_REVERSED, 'run_migrations_online()')} runs the migrations or "
                "loads a revision"
            ],
        ),
    }
    for label, (source, expected) in cases.items():
        assert source != _GOOD, label
        assert env_py_problems("acl", source) == expected, label


# Each statement binds NAME once more, on the line marked `# binds`.
_REBINDINGS = {
    "a def": "def NAME(x):  # binds\n    pass\n\n\n",
    "a class": "class NAME:  # binds\n    pass\n\n\n",
    "an import": "from somewhere import NAME  # binds\n",
    "a module import": "import NAME  # binds\n",
    "an import inside a function": "def helper():\n    from somewhere import NAME  # binds\n\n\n",
    "an assignment": "NAME = object()  # binds\n",
    "a tuple assignment": "first, NAME = 1, 2  # binds\n",
    "an annotated assignment": "NAME: object = None  # binds\n",
    "an augmented assignment": "NAME += ()  # binds\n",
    "a for target": "for NAME in ():  # binds\n    pass\n",
    "a with target": "with nullcontext() as NAME:  # binds\n    pass\n",
    "a walrus": "(NAME := None)  # binds\n",
    "a comprehension variable": "seen = [NAME for NAME in ()]  # binds\n",
    "a parameter": "def helper(NAME=None):  # binds\n    pass\n\n\n",
    "a lambda parameter": "helper = lambda NAME: NAME  # binds\n",
    "an except name": "try:\n    pass\nexcept Exception as NAME:  # binds\n    pass\n",
    "a match capture": "match 1:\n    case NAME:  # binds\n        pass\n",
    "a match star": "match ():\n    case [*NAME]:  # binds\n        pass\n",
    "a match mapping rest": "match {}:\n    case {**NAME}:  # binds\n        pass\n",
    "a global assigned in a function": (
        "def helper():\n    global NAME\n    NAME = None  # binds\n\n\n"
    ),
    "a del": "del NAME  # binds\n",
}


def test_the_detector_reports_a_second_binding_of_the_helper_or_settings():
    imports = {
        "export_db_schema": "from herd_common.schema_init import alembic_config_value, "
        "export_db_schema",
        "settings": "from app.config import settings",
        "schema_init": "from herd_common import schema_init",
    }
    module_form = _GOOD.replace(
        imports["export_db_schema"],
        imports["schema_init"] + "\nfrom herd_common.schema_init import alembic_config_value",
    ).replace(_EXPORT, "schema_init.export_db_schema(settings.db_schema)\n")
    export_line = {"export_db_schema": _EXPORT, "settings": _EXPORT}
    export_line["schema_init"] = "schema_init.export_db_schema(settings.db_schema)\n"
    for name, base in (
        ("export_db_schema", _GOOD),
        ("settings", _GOOD),
        ("schema_init", module_form),
    ):
        assert env_py_problems("acl", base) == [], name
        for label, statement in _REBINDINGS.items():
            source = base.replace(
                export_line[name], statement.replace("NAME", name) + export_line[name]
            )
            lines = source.splitlines()
            again = next(i for i, line in enumerate(lines) if "# binds" in line) + 1
            first = lines.index(imports[name]) + 1
            assert env_py_problems("acl", source) == [
                f"service acl: migrations/env.py binds {name} 2 times (lines {first}, "
                f"{again}), expected once: only its import may bind it"
            ], (name, label)


_REVISION = '''"""Add a table.

Revision ID: 0002
Revises: 0001
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table("things", sa.Column("id", sa.Integer, primary_key=True), schema=_schema)


def downgrade() -> None:
    op.drop_table("things", schema=_schema)
'''
_READ = 'os.environ.get("DB_SCHEMA") or None'


def test_the_revision_check_accepts_the_common_shape_and_its_layouts():
    assert revision_read_problems("v.py", _REVISION) == []
    honest = {
        "a trailing comment": _REVISION.replace(_READ, _READ + "  # the schema"),
        "parentheses": _REVISION.replace(_READ, f"({_READ})"),
        "spread over lines": _REVISION.replace(
            _READ, '(\n    os.environ.get(\n        "DB_SCHEMA"\n    )\n    or None\n)'
        ),
        "single quotes": _REVISION.replace('"DB_SCHEMA"', "'DB_SCHEMA'"),
        "moved below the functions": _REVISION.replace(f"_schema = {_READ}\n", "")
        + f"\n\n_schema = {_READ}\n",
    }
    for label, source in honest.items():
        assert source != _REVISION, label
        assert revision_read_problems("v.py", source) == [], label
    inventory = _REVISION.replace(_READ, 'os.getenv("DB_SCHEMA", "inventory")')
    assert (
        revision_read_problems("v.py", inventory, '_schema = os.getenv("DB_SCHEMA", "inventory")')
        == []
    )


def test_the_revision_check_names_each_other_read():
    held = f"`{COMMON_READ}` at its top level"
    missing = f"v.py: holds {held} 0 times, expected once"
    twice = f"v.py: holds {held} 2 times, expected once"

    def named(count: int) -> str:
        return f'v.py: names "DB_SCHEMA" {count} times, expected once, in that statement'

    cases = {
        "no read": (_REVISION.replace(f"_schema = {_READ}\n", ""), [missing, named(0)]),
        "a default schema": (
            _REVISION.replace(_READ, 'os.getenv("DB_SCHEMA", "inventory")'),
            [missing],
        ),
        "a default inside get": (
            _REVISION.replace(_READ, 'os.environ.get("DB_SCHEMA", "public") or None'),
            [missing],
        ),
        "a subscript": (_REVISION.replace(_READ, 'os.environ["DB_SCHEMA"]'), [missing]),
        "no `or None`": (_REVISION.replace(_READ, 'os.environ.get("DB_SCHEMA")'), [missing]),
        "another name": (_REVISION.replace("_schema = ", "schema = ", 1), [missing]),
        "read inside upgrade": (
            _REVISION.replace(f"_schema = {_READ}\n", "").replace(
                "def upgrade() -> None:\n", f"def upgrade() -> None:\n    _schema = {_READ}\n"
            ),
            [missing],
        ),
        "read twice": (
            _REVISION.replace(f"_schema = {_READ}\n", f"_schema = {_READ}\n_schema = {_READ}\n"),
            [twice, named(2)],
        ),
        "a second read elsewhere": (
            _REVISION.replace(
                "def downgrade() -> None:\n",
                'def downgrade() -> None:\n    assert os.environ.get("DB_SCHEMA")\n',
            ),
            [named(2)],
        ),
    }
    for label, (source, expected) in cases.items():
        assert source != _REVISION, label
        assert revision_read_problems("v.py", source) == expected, label


def test_a_read_exception_goes_stale_when_its_file_goes_or_conforms(tmp_path):
    versions = tmp_path / "services" / "svc" / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_conforms.py").write_text(_REVISION)
    (versions / "0002_other.py").write_text(
        _REVISION.replace(_READ, 'os.getenv("DB_SCHEMA", "svc")')
    )
    statement = '_schema = os.getenv("DB_SCHEMA", "svc")'
    exceptions = {
        f"services/svc/migrations/versions/{name}": (statement, "why")
        for name in ("0001_conforms.py", "0002_other.py", "0003_gone.py")
    }
    assert stale_read_exceptions(exceptions, tmp_path) == [
        "services/svc/migrations/versions/0001_conforms.py: reads DB_SCHEMA in the common "
        "shape now",
        "services/svc/migrations/versions/0003_gone.py: no such revision file",
    ]
    assert revision_files(tmp_path / "services") == sorted(versions.glob("*.py"))
