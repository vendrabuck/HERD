"""Static pin: every schema-owning service upgrades its schema at start (issue #1349).

A service brings its schema to its build's Alembic head inside its lifespan, through
`herd_common.schema_init.create_all_and_stamp(..., migrate=...)`, so uvicorn answers
nothing, the compose healthcheck's `/health` included, until the schema is at the
head. That holds only if each link below is in place, so a thirteenth service, or an
edit to one of the eleven, cannot drop one silently.

What is checked, without a stack or Docker (YAML, Python ASTs, and Dockerfile text):

- the schema-owning services are DERIVED, twice, and must agree: the services of
  `docker-compose.yml` whose `environment` sets `DB_SCHEMA`, and the directories
  `services/*` holding a `migrations/env.py`. `config` (no database) and `common` (no
  container) are in neither, with no special case;
- each such compose service sets `DB_MIGRATE_ON_START` to exactly
  `${DB_MIGRATE_ON_START:-true}` (on by default; the operator's opt-out is `.env`);
- its compose healthcheck's `test` asks for `/health`; the base file gives it no
  `command`, and its Dockerfile's `CMD` starts `uvicorn app.main:app`; a `command` in
  `docker-compose.override.yml` starts `uvicorn app.main:app` too (so the lifespan
  that holds the upgrade is what runs before `/health` can answer); neither passes
  uvicorn `--lifespan off` (as two words or as `--lifespan=off`);
- its `app/main.py` holds exactly one call of `create_all_and_stamp`, passing
  `schema=settings.db_schema`, `service="<the compose service name>"`, and
  `migrate=settings.db_migrate_on_start` (issue #1867 for `schema`: the services' own
  suites run on SQLite, which has no schemas, so a call that drops it passes them).
  The innermost function around the call, the holder, is an `async def` of any name,
  and is the function the module's top level binds that name to at its end;
- the app those commands serve, the top-level `app` of `app/main.py`, gets as its
  lifespan the holder, or a top-level function that calls the holder by name,
  directly or through other top-level functions it calls by name, from anywhere in
  its body (issue #1867: an app built without the lifespan starts with no schema step
  at all). `app` is resolved through straight-line top-level statements in order,
  the last binding winning: bound to `FastAPI(...)` (or `<module>.FastAPI(...)`), its
  lifespan is the `lifespan=` keyword, none when absent or `None`; bound to a name,
  it is what that name holds after the statements before it in the same scope (a
  name none of them binds is reported); bound to a call of a top-level function
  (a factory), it is what each `return` directly in that function's body gives, read
  the same way over the statements before that `return`, where a return value may be
  `FastAPI(...)` or a name but not another call. A later straight-line
  `<name>.router.lifespan_context = <x>` in the same scope sets the lifespan to `<x>`.
  FastAPI takes `lifespan` by keyword only (pinned against the installed FastAPI
  below), so no positional form exists. Reported as not followed, rather than read:
  `**` unpacking into `FastAPI(...)`; a `lifespan_context` set anywhere else (inside
  a function, in a block, on another object such as an alias of the router, or before
  the name is bound); a binding of a name being resolved inside a block, as a loop,
  `with`, or tuple target, or by `:=` (for `app`, anywhere in the module outside a
  function or class body; for a name `app` is resolved through, in the statements
  before that point); a `global app` in a function; a factory
  `return` inside a block; a factory with no `return`, or with a bare one; and `app`
  bound to anything else (an import, a class, another call);
- its `migrations/env.py` sets `sqlalchemy.url` to
  `alembic_config_value(settings.database_url)`, the escape Alembic's ConfigParser
  needs for a percent-encoded URL;
- a `docker-compose.override.yml` entry whose command runs `uvicorn --reload` and
  which bind-mounts a host directory at the image's `/app/migrations` or at a parent
  of it passes `--reload-exclude /app/migrations` (absolute; uvicorn's watcher
  ignores a relative excluded directory, which the last test here pins against the
  installed uvicorn), so saving a revision file does not restart the service, whose
  start would apply the revision as it stands.

The detector tests at the bottom feed each check a broken input that must be
reported and an honest variation that must pass.

Limits. Not seen: whether the lifespan reaches the call (an early `return` or a
branch around it; a call of the holder on a branch the lifespan never takes still
counts), what `settings.db_migrate_on_start` resolves to at run time (an
`.env` or config.json value), compose files outside this repository or passed with
`-f`, an override file other than `docker-compose.override.yml`, an `entrypoint`
that runs something before the `CMD`, and whether the healthcheck's probe reaches the
service's own port. Of the served app's lifespan: a name inside a function is taken
to be the top-level function of that name even where a parameter or a local shadows
it; calls are followed only by a bare name (`f(...)`), not through an attribute, a
`functools.partial`, or a lambda (a lambda or any other expression given as the
lifespan is reported, not followed); a `global` statement for any name but `app` is
not looked for; nor are a binding or a lifespan set through `setattr` or `globals()`,
`app.router` replaced, a middleware that does not pass the ASGI `lifespan` scope on,
uvicorn's lifespan turned off through the `UVICORN_LIFESPAN` environment variable,
uvicorn's `--factory` option, and whether the function given as the lifespan has the
form Starlette expects (an `@asynccontextmanager`). The reload check takes the
image's migrations directory to be
`/app/migrations` (each Dockerfile's `WORKDIR /app` and its `COPY` to `migrations/`)
without reading the Dockerfile; it counts a short-syntax volume as a bind mount when
its source starts with `.`, `/`, or `~`, and a long-syntax one when its `type` is
`bind`; it reads the override's `command` only, so a reloader started some other way
is not seen.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path, PurePosixPath

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
BASE = REPO_ROOT / "docker-compose.yml"
OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
KNOB = "DB_MIGRATE_ON_START"
KNOB_VALUE = "${DB_MIGRATE_ON_START:-true}"
SETTING = "settings.db_migrate_on_start"
SCHEMA_SETTING = "settings.db_schema"
URL_VALUE = "alembic_config_value(settings.database_url)"
_UVICORN = re.compile(r"^uvicorn\s+app\.main:app(\s|$)")
MIGRATIONS_IN_IMAGE = PurePosixPath("/app/migrations")
# The module attribute `uvicorn app.main:app` serves (the _UVICORN checks below).
SERVED = "app"


def compose_schema_services(services: dict) -> set[str]:
    """Compose services whose environment sets DB_SCHEMA."""
    found = set()
    for name, spec in services.items():
        environment = (spec or {}).get("environment") or {}
        if isinstance(environment, dict) and "DB_SCHEMA" in environment:
            found.add(name)
        elif isinstance(environment, list) and any(
            str(item).split("=", 1)[0] == "DB_SCHEMA" for item in environment
        ):
            found.add(name)
    return found


def chain_services(services_dir: Path = SERVICES_DIR) -> set[str]:
    """Service directories that hold an Alembic environment."""
    return {path.parent.parent.name for path in services_dir.glob("*/migrations/env.py")}


def _command_text(command) -> str:
    if command is None:
        return ""
    return command if isinstance(command, str) else " ".join(str(word) for word in command)


def compose_problems(name: str, spec: dict, override_spec: dict | None) -> list[str]:
    problems = []
    environment = spec.get("environment") or {}
    value = environment.get(KNOB) if isinstance(environment, dict) else None
    if value != KNOB_VALUE:
        problems.append(f"service {name}: {KNOB} is {value!r}, expected {KNOB_VALUE!r}")
    test = _command_text((spec.get("healthcheck") or {}).get("test"))
    if "/health" not in test:
        problems.append(f"service {name}: the healthcheck does not ask for /health ({test!r})")
    if spec.get("command") is not None:
        problems.append(
            f"service {name}: docker-compose.yml sets a command; the image CMD must run"
        )
    override_command = (override_spec or {}).get("command")
    if override_command is not None and not _UVICORN.match(_command_text(override_command)):
        problems.append(
            f"service {name}: docker-compose.override.yml's command does not start "
            f"uvicorn app.main:app ({_command_text(override_command)!r})"
        )
    if override_command is not None and _lifespan_off(_command_text(override_command).split()):
        problems.append(
            f"service {name}: docker-compose.override.yml's command runs uvicorn with "
            "--lifespan off, so the lifespan never runs"
        )
    return problems


def _lifespan_off(words: list[str]) -> bool:
    """Whether uvicorn's arguments turn the ASGI lifespan off."""
    return "--lifespan=off" in words or any(
        word == "--lifespan" and following == "off"
        for word, following in zip(words, words[1:], strict=False)
    )


def _bind_targets(volumes) -> list[PurePosixPath]:
    """Container paths of the host directories a compose `volumes` list bind-mounts."""
    targets = []
    for volume in volumes or []:
        if isinstance(volume, dict):
            if volume.get("type") == "bind" and volume.get("target"):
                targets.append(PurePosixPath(volume["target"]))
            continue
        parts = str(volume).split(":")
        if len(parts) >= 2 and parts[0].startswith((".", "/", "~")):
            targets.append(PurePosixPath(parts[1]))
    return targets


def _reload_excludes(words: list[str]) -> set[PurePosixPath]:
    excluded = set()
    for index, word in enumerate(words):
        if word == "--reload-exclude" and index + 1 < len(words):
            excluded.add(PurePosixPath(words[index + 1]))
        elif word.startswith("--reload-exclude="):
            excluded.add(PurePosixPath(word.split("=", 1)[1]))
    return excluded


def reload_exclude_problems(name: str, override_spec: dict | None) -> list[str]:
    """A dev reloader over a host mount of the migrations must not watch them."""
    spec = override_spec or {}
    command = spec.get("command")
    words = command.split() if isinstance(command, str) else [str(w) for w in command or []]
    if "--reload" not in words:
        return []
    mounted = [
        target
        for target in _bind_targets(spec.get("volumes"))
        if target == MIGRATIONS_IN_IMAGE or target in MIGRATIONS_IN_IMAGE.parents
    ]
    if not mounted or MIGRATIONS_IN_IMAGE in _reload_excludes(words):
        return []
    return [
        f"service {name}: docker-compose.override.yml bind-mounts {mounted[0]} and runs "
        f"uvicorn --reload without --reload-exclude {MIGRATIONS_IN_IMAGE}, so saving a "
        "revision file restarts the service, which applies the revision as it stands"
    ]


def dockerfile_problems(name: str, dockerfile_text: str) -> list[str]:
    commands = [line for line in dockerfile_text.splitlines() if line.startswith("CMD")]
    if not commands:
        return [f"service {name}: its Dockerfile has no CMD"]
    last = commands[-1][len("CMD") :].strip()
    try:
        words = ast.literal_eval(last) if last.startswith("[") else last.split()
    except (ValueError, SyntaxError):
        return [f"service {name}: its Dockerfile CMD is not readable ({last!r})"]
    if not _UVICORN.match(" ".join(words)):
        return [f"service {name}: its Dockerfile CMD does not start uvicorn app.main:app"]
    if _lifespan_off(words):
        return [f"service {name}: its Dockerfile CMD runs uvicorn with --lifespan off"]
    return []


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _walk_scope(statements: list[ast.stmt]):
    """Every node of `statements`, not descending into a nested function, class, or lambda."""
    todo: list[ast.AST] = list(statements)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _SCOPES):
            todo.extend(ast.iter_child_nodes(node))


def _is_fastapi(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return getattr(func, "id", None) == "FastAPI" or getattr(func, "attr", None) == "FastAPI"


def _top_level_functions(tree: ast.Module) -> dict[str, _Function]:
    """The function each name is bound to by the module's top level, at its end.

    A later top-level binding of the name by anything but a def (an assignment, an
    import, a class, a loop or `with` target, in a block or not) unbinds it here.
    """
    bound: dict[str, _Function] = {}
    for statement in tree.body:
        if isinstance(statement, _Function):
            bound[statement.name] = statement
            continue
        if isinstance(statement, ast.ClassDef):
            bound.pop(statement.name, None)
            continue
        for node in _walk_scope([statement]):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bound.pop(node.id, None)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                for alias in node.names:
                    bound.pop((alias.asname or alias.name).split(".")[0], None)
            elif isinstance(node, _Function | ast.ClassDef):
                bound.pop(node.name, None)
    return bound


def _reaches(start: _Function, target: _Function, functions: dict[str, _Function]) -> bool:
    """Whether `start` is `target` or calls it by name, directly or through functions
    of the top level it calls by name (a call anywhere in a body, on any branch)."""
    seen: set[int] = set()
    todo = [start]
    while todo:
        function = todo.pop()
        if function is target:
            return True
        if id(function) in seen:
            continue
        seen.add(id(function))
        for statement in function.body:
            for node in ast.walk(statement):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) in functions:
                    todo.append(functions[node.func.id])
    return False


def _binding(statement: ast.stmt, name: str) -> ast.AST | None:
    """What a straight-line statement binds `name` to: an expression, the statement
    itself for an import, def, or class of that name, or None when it does not bind it."""
    if isinstance(statement, ast.Assign):
        for target in statement.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return statement.value
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        if isinstance(statement.target, ast.Name) and statement.target.id == name:
            return statement.value
    elif isinstance(statement, ast.Import | ast.ImportFrom):
        if any((a.asname or a.name).split(".")[0] == name for a in statement.names):
            return statement
    elif isinstance(statement, _Function | ast.ClassDef) and statement.name == name:
        return statement
    return None


def _router_lifespan_target(statement: ast.stmt, name: str) -> ast.Attribute | None:
    """The target of a straight-line `<name>.router.lifespan_context = ...`, else None."""
    targets = (
        statement.targets
        if isinstance(statement, ast.Assign)
        else [statement.target]
        if isinstance(statement, ast.AnnAssign) and statement.value is not None
        else []
    )
    for target in targets:
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "lifespan_context"
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "router"
            and isinstance(target.value.value, ast.Name)
            and target.value.value.id == name
        ):
            return target
    return None


class _ServedApp:
    """Which lifespans the app `uvicorn app.main:app` serves can end up with.

    `lifespans` holds one entry per way the module can build the served app (one, or
    one per `return` of a factory): the expression the lifespan is set to last, or None
    when it is never set. `followed` holds the binding and `lifespan_context` target
    nodes the resolution read, so anything else that binds the same name, or sets a
    `lifespan_context`, is reported as not followed.
    """

    def __init__(self, tree: ast.Module, functions: dict[str, _Function]) -> None:
        self.functions = functions
        self.followed: set[int] = set()
        self.problems: list[str] = []
        resolved = self._in_scope(tree.body, SERVED, factory_allowed=True)
        self.lifespans: list[ast.expr | None] = resolved if resolved is not None else []
        if resolved is None:
            self.problems.append(
                f"app/main.py binds no top-level {SERVED}, the object "
                f"`uvicorn app.main:{SERVED}` serves"
            )
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "lifespan_context"
                and isinstance(node.ctx, ast.Store)
                and id(node) not in self.followed
            ):
                self.problems.append(
                    f"app/main.py line {node.lineno} sets {ast.unparse(node)} where this guard "
                    "does not follow it; set the lifespan in FastAPI(lifespan=...) or extend "
                    "the guard"
                )
            elif isinstance(node, ast.Global) and SERVED in node.names:
                self.problems.append(
                    f"app/main.py line {node.lineno} rebinds {SERVED} from a function "
                    "(global), which this guard does not follow"
                )

    def _in_scope(
        self, statements: list[ast.stmt], name: str, *, factory_allowed: bool
    ) -> list[ast.expr | None] | None:
        """The lifespans of what `name` holds after `statements`, read in order; None
        when no straight-line statement among them binds it."""
        current: list[ast.expr | None] | None = None
        for node in _walk_scope(statements):
            # A bare annotation (`app: FastAPI`) binds nothing.
            if isinstance(node, ast.AnnAssign) and node.value is None:
                self.followed.add(id(node.target))
        for index, statement in enumerate(statements):
            value = _binding(statement, name)
            if value is not None:
                if isinstance(statement, ast.Assign | ast.AnnAssign):
                    targets = (
                        statement.targets
                        if isinstance(statement, ast.Assign)
                        else [statement.target]
                    )
                    self.followed.update(id(t) for t in targets if isinstance(t, ast.Name))
                current = self._of_value(value, statements[:index], factory_allowed)
                continue
            target = _router_lifespan_target(statement, name)
            if target is not None and current is not None:
                self.followed.add(id(target))
                current = [statement.value]
        for node in _walk_scope(statements):
            if (
                isinstance(node, ast.Name)
                and node.id == name
                and isinstance(node.ctx, ast.Store)
                and id(node) not in self.followed
            ):
                self.problems.append(
                    f"app/main.py line {node.lineno} binds {name} inside a block or a target "
                    "this guard does not follow"
                )
        return current

    def _of_value(
        self, value: ast.AST, earlier: list[ast.stmt], factory_allowed: bool
    ) -> list[ast.expr | None]:
        if _is_fastapi(value):
            assert isinstance(value, ast.Call)
            if any(keyword.arg is None for keyword in value.keywords):
                self.problems.append(
                    f"app/main.py line {value.lineno} passes ** to FastAPI(...), which this "
                    "guard does not follow"
                )
                return []
            return [_keyword(value, "lifespan")]
        if isinstance(value, ast.Name):
            resolved = self._in_scope(earlier, value.id, factory_allowed=factory_allowed)
            if resolved is not None:
                return resolved
        elif (
            factory_allowed
            and isinstance(value, ast.Call)
            and getattr(value.func, "id", None) in self.functions
        ):
            return self._of_factory(self.functions[value.func.id])
        shown = ast.unparse(value).splitlines()[0]
        self.problems.append(
            f"{SERVED} is bound to {shown}, not to FastAPI(...), a name bound to one before "
            "it, or a call of a top-level function of app/main.py that returns one"
        )
        return []

    def _of_factory(self, factory: _Function) -> list[ast.expr | None]:
        lifespans: list[ast.expr | None] = []
        direct = [s for s in factory.body if isinstance(s, ast.Return)]
        nested = [
            node
            for node in _walk_scope(factory.body)
            if isinstance(node, ast.Return) and node not in direct
        ]
        for node in nested:
            self.problems.append(
                f"app/main.py line {node.lineno}: {factory.name} returns inside a block, "
                "which this guard does not follow"
            )
        if not direct:
            self.problems.append(f"{factory.name}, which builds {SERVED}, has no return")
        for statement in direct:
            index = factory.body.index(statement)
            if statement.value is None:
                self.problems.append(f"{factory.name}, which builds {SERVED}, returns None")
            else:
                lifespans += self._of_value(
                    statement.value, factory.body[:index], factory_allowed=False
                )
        return lifespans


def served_lifespan_problems(tree: ast.Module, holder: _Function) -> list[str]:
    """Why the served app might start without running `holder` (empty when it cannot)."""
    functions = _top_level_functions(tree)
    if functions.get(holder.name) is not holder:
        return [
            f"create_all_and_stamp is called in {holder.name}, which is not a function the "
            "top level of app/main.py binds that name to"
        ]
    served = _ServedApp(tree, functions)
    problems = list(served.problems)
    for lifespan in served.lifespans:
        if lifespan is None or (isinstance(lifespan, ast.Constant) and lifespan.value is None):
            problems.append(
                f"the served app gets no lifespan, so {holder.name}, which calls "
                "create_all_and_stamp, never runs"
            )
        elif not (isinstance(lifespan, ast.Name) and lifespan.id in functions):
            problems.append(
                f"the served app's lifespan is {ast.unparse(lifespan)}, not a function "
                "app/main.py defines at its top level"
            )
        elif not _reaches(functions[lifespan.id], holder, functions):
            problems.append(
                f"the served app's lifespan is {lifespan.id}, which never calls "
                f"{holder.name}, the function that calls create_all_and_stamp"
            )
    return problems


def main_problems(name: str, source: str) -> list[str]:
    tree = ast.parse(source)
    calls: list[tuple[ast.Call, _Function | None]] = []

    def visit(node: ast.AST, function: _Function | None) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, _Function) else function
            if isinstance(child, ast.Call):
                func = child.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if called == "create_all_and_stamp":
                    calls.append((child, function))
            visit(child, inner)

    visit(tree, None)
    if len(calls) != 1:
        return [f"service {name}: app/main.py calls create_all_and_stamp {len(calls)} times"]
    call, holder = calls[0]
    problems = []
    if not isinstance(holder, ast.AsyncFunctionDef):
        problems.append(f"service {name}: create_all_and_stamp is called outside an async def")
    else:
        problems += [f"service {name}: {p}" for p in served_lifespan_problems(tree, holder)]
    for keyword, expected in (("schema", SCHEMA_SETTING), ("migrate", SETTING)):
        value = _keyword(call, keyword)
        if value is None or ast.unparse(value) != expected:
            shown = ast.unparse(value) if value is not None else None
            problems.append(
                f"service {name}: the call passes {keyword}={shown}, expected {expected}"
            )
    service = _keyword(call, "service")
    if not (isinstance(service, ast.Constant) and service.value == name):
        problems.append(f'service {name}: the call does not pass service="{name}"')
    return problems


def env_py_problems(name: str, source: str) -> list[str]:
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "set_main_option"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "sqlalchemy.url"
        ):
            if ast.unparse(node.args[1]) == URL_VALUE:
                return []
            shown = ast.unparse(node.args[1])
            return [f"service {name}: migrations/env.py sets sqlalchemy.url to {shown}"]
    return [f"service {name}: migrations/env.py never sets sqlalchemy.url"]


def _base_services() -> dict:
    return yaml.safe_load(BASE.read_text())["services"]


def _override_services() -> dict:
    return yaml.safe_load(OVERRIDE.read_text()).get("services") or {}


# -- The real tree --------------------------------------------------------------------


def test_the_schema_owning_services_agree_between_compose_and_the_chains():
    from_compose = compose_schema_services(_base_services())
    from_chains = chain_services()
    assert from_compose == from_chains, (
        f"in compose only: {sorted(from_compose - from_chains)}; "
        f"with a chain only: {sorted(from_chains - from_compose)}"
    )
    # The docs name the eleven (docs/ENV_VARS.md, Schema upgrade at start; OPS-SCHEMA-11
    # in docs/specs/operations-and-observability.md); the wiring itself is derived.
    assert len(from_compose) == 11, (
        f"{len(from_compose)} schema-owning services ({sorted(from_compose)}), the docs "
        "name eleven: a service added or removed with its wiring in place needs the list "
        "in docs/ENV_VARS.md (Schema upgrade at start), the count in OPS-SCHEMA-11, and "
        "this number updated"
    )
    assert "config" not in from_compose and "common" not in from_chains


def test_every_schema_owning_service_is_wired_for_the_upgrade_at_start():
    base, override = _base_services(), _override_services()
    problems = []
    for name in sorted(compose_schema_services(base)):
        directory = SERVICES_DIR / name
        problems += compose_problems(name, base[name], override.get(name))
        problems += reload_exclude_problems(name, override.get(name))
        problems += dockerfile_problems(name, (directory / "Dockerfile").read_text())
        problems += main_problems(name, (directory / "app" / "main.py").read_text())
        problems += env_py_problems(name, (directory / "migrations" / "env.py").read_text())
    assert not problems, "\n".join(problems)


# -- The detectors, in both directions ------------------------------------------------

_GOOD_SPEC = {
    "environment": {"DB_SCHEMA": "acl", KNOB: KNOB_VALUE},
    "healthcheck": {"test": ["CMD-SHELL", "python -c \"urlopen('http://localhost:8000/health')\""]},
}

_GOOD_LIFESPAN = """
@asynccontextmanager
async def lifespan(app):
    await create_all_and_stamp(
        engine, Base.metadata, schema=settings.db_schema, script_location=here,
        service="acl", migrate=settings.db_migrate_on_start,
    )
    yield
"""

_OTHER = """
@asynccontextmanager
async def other(app):
    yield
"""

_GOOD_MAIN = _GOOD_LIFESPAN + '\napp = FastAPI(title="ACL", lifespan=lifespan)\n'


def test_compose_detector_reports_a_missing_or_wrong_knob_and_accepts_the_right_one():
    assert compose_problems("acl", _GOOD_SPEC, None) == []
    for value in (None, "${DB_MIGRATE_ON_START:-false}", "${OTHER:-true}", "true"):
        environment = {"DB_SCHEMA": "acl"} | ({KNOB: value} if value else {})
        problems = compose_problems("acl", {**_GOOD_SPEC, "environment": environment}, None)
        assert len(problems) == 1 and KNOB in problems[0], value


def test_compose_detector_reports_a_command_or_a_probe_that_skips_the_lifespan():
    assert compose_problems("acl", {**_GOOD_SPEC, "command": "sleep 1"}, None)
    assert compose_problems("acl", {**_GOOD_SPEC, "healthcheck": {"test": "true"}}, None)
    assert compose_problems("acl", _GOOD_SPEC, {"command": "python -m http.server 8000"})
    reload = {"command": "uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"}
    assert compose_problems("acl", _GOOD_SPEC, reload) == []
    for off in ("--lifespan off", "--lifespan=off"):
        problems = compose_problems("acl", _GOOD_SPEC, {"command": f"{reload['command']} {off}"})
        assert problems == [
            "service acl: docker-compose.override.yml's command runs uvicorn with "
            "--lifespan off, so the lifespan never runs"
        ], off
    lifespan_on = {"command": ["uvicorn", "app.main:app", "--lifespan", "on"]}
    assert compose_problems("acl", _GOOD_SPEC, lifespan_on) == []


def test_dockerfile_detector():
    assert dockerfile_problems("acl", 'CMD ["uvicorn", "app.main:app", "--port", "8000"]\n') == []
    assert dockerfile_problems("acl", 'CMD ["python", "-m", "http.server"]\n')
    assert dockerfile_problems("acl", "FROM python\n")
    off = "service acl: its Dockerfile CMD runs uvicorn with --lifespan off"
    assert dockerfile_problems("acl", 'CMD ["uvicorn", "app.main:app", "--lifespan", "off"]\n') == [
        off
    ]
    assert dockerfile_problems("acl", "CMD uvicorn app.main:app --lifespan=off\n") == [off]
    assert dockerfile_problems("acl", 'CMD ["uvicorn", "app.main:app", "--lifespan", "on"]\n') == []


def test_main_detector_reports_each_broken_call_and_accepts_an_honest_reorder():
    assert main_problems("acl", _GOOD_MAIN) == []
    reordered = _GOOD_MAIN.replace(
        'service="acl", migrate=settings.db_migrate_on_start,',
        'migrate=settings.db_migrate_on_start, log=logger, service="acl",',
    )
    assert main_problems("acl", reordered) == []
    broken = {
        "no migrate": _GOOD_MAIN.replace("migrate=settings.db_migrate_on_start,", ""),
        "literal migrate": _GOOD_MAIN.replace("settings.db_migrate_on_start", "True"),
        "wrong service": _GOOD_MAIN.replace('service="acl"', 'service="auth"'),
        "outside lifespan": _GOOD_MAIN.replace("async def lifespan", "async def startup"),
        "no call": "async def lifespan(app):\n    yield\n",
        "two calls": _GOOD_MAIN + _GOOD_MAIN.replace("lifespan", "lifespan_two"),
        "in a plain def": _GOOD_MAIN.replace("async def lifespan", "def lifespan"),
        "at the top level": "create_all_and_stamp(engine, Base.metadata)\n",
    }
    for label, source in broken.items():
        assert main_problems("acl", source), label


def test_main_detector_requires_the_call_to_pass_the_settings_schema():
    # SQLite has no schemas, so no unit suite can see a call that drops the deployed one.
    for shown in ("None", "''", "'acl'", "settings.db_schema or None", "DB_SCHEMA"):
        source = _GOOD_MAIN.replace("schema=settings.db_schema", f"schema={shown}")
        assert main_problems("acl", source) == [
            f"service acl: the call passes schema={shown}, expected settings.db_schema"
        ], shown
    no_schema = _GOOD_MAIN.replace("schema=settings.db_schema, ", "")
    assert main_problems("acl", no_schema) == [
        "service acl: the call passes schema=None, expected settings.db_schema"
    ]


# Each shape below must be reported: the app `uvicorn app.main:app` serves would start
# without running the function that calls create_all_and_stamp (or the guard cannot tell).
_UNBOUND = {
    "no lifespan argument": _GOOD_LIFESPAN + 'app = FastAPI(title="ACL")\n',
    "lifespan=None": _GOOD_LIFESPAN + "app = FastAPI(lifespan=None)\n",
    "a different function": _GOOD_LIFESPAN + _OTHER + "app = FastAPI(lifespan=other)\n",
    "an imported lifespan": _GOOD_LIFESPAN
    + "from herd_common.internal_client import internal_client_lifespan\n"
    + "app = FastAPI(lifespan=internal_client_lifespan)\n",
    "a lambda": _GOOD_LIFESPAN + "app = FastAPI(lifespan=lambda app: lifespan(app))\n",
    "keyword unpacking": _GOOD_LIFESPAN + "app = FastAPI(**{'lifespan': lifespan})\n",
    "overwritten on the router": _GOOD_MAIN + _OTHER + "app.router.lifespan_context = other\n",
    "overwritten with None": _GOOD_MAIN + "app.router.lifespan_context = None\n",
    "router set before the app is built": _GOOD_LIFESPAN
    + "app.router.lifespan_context = lifespan\napp = FastAPI()\n",
    "overwritten inside a function": _GOOD_MAIN
    + _OTHER
    + "def configure():\n    app.router.lifespan_context = other\n",
    "overwritten through an alias of the router": _GOOD_MAIN
    + _OTHER
    + "router = app.router\nrouter.lifespan_context = other\n",
    "overwritten in a block": _GOOD_MAIN
    + _OTHER
    + "if DEBUG:\n    app.router.lifespan_context = other\n",
    "a factory that drops it": _GOOD_LIFESPAN
    + "def create_app():\n    return FastAPI(title='ACL')\n\napp = create_app()\n",
    "a factory whose local app drops it": _GOOD_LIFESPAN
    + "def create_app():\n    application = FastAPI()\n    return application\n\n"
    + "app = create_app()\n",
    "a factory that overwrites it": _GOOD_LIFESPAN
    + _OTHER
    + "def create_app():\n    application = FastAPI(lifespan=lifespan)\n"
    + "    application.router.lifespan_context = other\n    return application\n\n"
    + "app = create_app()\n",
    "a factory with a branch": _GOOD_LIFESPAN
    + "def create_app(debug=False):\n    if debug:\n        return FastAPI()\n"
    + "    return FastAPI(lifespan=lifespan)\n\napp = create_app()\n",
    "a factory that returns nothing": _GOOD_LIFESPAN
    + "def create_app():\n    FastAPI(lifespan=lifespan)\n\napp = create_app()\n",
    "an imported factory": _GOOD_LIFESPAN
    + "from app.factory import create_app\napp = create_app()\n",
    "two apps, the served one without it": _GOOD_LIFESPAN
    + "admin = FastAPI(lifespan=lifespan)\napp = FastAPI()\n",
    "the one with it mounted on the served one": _GOOD_LIFESPAN
    + "api = FastAPI(lifespan=lifespan)\napp = FastAPI()\napp.mount('/', api)\n",
    "the served app rebound later": _GOOD_MAIN + "app = FastAPI()\n",
    "the served app rebound by an import": _GOOD_MAIN + "from app.other import app\n",
    "the served app rebound in a block": _GOOD_MAIN + "if DEBUG:\n    app = FastAPI()\n",
    "the served app rebound in a loop": _GOOD_MAIN + "for app in (FastAPI(),):\n    pass\n",
    "the served app rebound as a with target": _GOOD_MAIN + "with build() as app:\n    pass\n",
    "the served app rebound by unpacking": _GOOD_MAIN + "app, admin = FastAPI(), FastAPI()\n",
    "the served app rebound by :=": _GOOD_MAIN + "(app := FastAPI())\n",
    "the served app rebound by a class": _GOOD_MAIN + "class app:\n    pass\n",
    "an alias rebound in a block before it is used": _GOOD_LIFESPAN
    + "api = FastAPI(lifespan=lifespan)\nif DEBUG:\n    api = FastAPI()\napp = api\n",
    "set on an alias of the app": _GOOD_MAIN
    + _OTHER
    + "api = app\napi.router.lifespan_context = other\n",
    "a factory whose local app is rebound in a block": _GOOD_LIFESPAN
    + "def create_app():\n    application = FastAPI(lifespan=lifespan)\n    if DEBUG:\n"
    + "        application = FastAPI()\n    return application\n\napp = create_app()\n",
    "a factory that returns another call": _GOOD_LIFESPAN
    + "def create_app():\n    return build()\n\napp = create_app()\n",
    "a factory with a bare return": _GOOD_LIFESPAN
    + "def create_app():\n    return\n\napp = create_app()\n",
    "the served app rebound from a function": _GOOD_MAIN
    + "def reset():\n    global app\n    app = FastAPI()\n",
    "the served app built only in a block": _GOOD_LIFESPAN
    + "if DEBUG:\n    app = FastAPI(lifespan=lifespan)\n",
    "no served app": _GOOD_LIFESPAN + "application = FastAPI(lifespan=lifespan)\n",
    "a served app of another class": _GOOD_LIFESPAN + "app = Starlette(lifespan=lifespan)\n",
    "a wrapper that only names it": _GOOD_LIFESPAN
    + "async def outer(app):\n    started = lifespan\n    yield\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    "the lifespan name rebound": _GOOD_LIFESPAN
    + _OTHER
    + "lifespan = other\napp = FastAPI(lifespan=lifespan)\n",
    "a later def of the same name": _GOOD_MAIN + "async def lifespan(app):\n    yield\n",
    "the call in a nested function": (
        "async def lifespan(app):\n    async def inner():\n"
        "        await create_all_and_stamp(engine, Base.metadata, schema=settings.db_schema,"
        ' service="acl", migrate=settings.db_migrate_on_start)\n    yield\n\n'
        "app = FastAPI(lifespan=lifespan)\n"
    ),
}

# Honest reshapings: each must pass.
_BOUND = {
    "as written": _GOOD_MAIN,
    "an annotated binding": _GOOD_LIFESPAN + "app: FastAPI = FastAPI(lifespan=lifespan)\n",
    "through the module": _GOOD_LIFESPAN + "app = fastapi.FastAPI(lifespan=lifespan)\n",
    "a renamed function": _GOOD_MAIN.replace("def lifespan", "def start_and_stop").replace(
        "lifespan=lifespan", "lifespan=start_and_stop"
    ),
    "a wrapper that calls it": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    async with lifespan(app):\n"
    + "        yield\n\napp = FastAPI(lifespan=outer)\n",
    "two wrappers": _GOOD_LIFESPAN
    + "def middle(app):\n    return lifespan(app)\n\n"
    + "@asynccontextmanager\nasync def outer(app):\n    async with middle(app):\n"
    + "        yield\n\napp = FastAPI(lifespan=outer)\n",
    "set on the router": _GOOD_LIFESPAN
    + "app = FastAPI()\napp.router.lifespan_context = lifespan\n",
    "set on the router over another": _GOOD_LIFESPAN
    + _OTHER
    + "app = FastAPI(lifespan=other)\napp.router.lifespan_context = lifespan\n",
    "an alias": _GOOD_LIFESPAN + "api = FastAPI(lifespan=lifespan)\napp = api\n",
    "an alias kept when the name moves on": _GOOD_LIFESPAN
    + "api = FastAPI(lifespan=lifespan)\napp = api\napi = FastAPI()\n",
    "a factory": _GOOD_LIFESPAN
    + "def create_app():\n    return FastAPI(lifespan=lifespan)\n\napp = create_app()\n",
    "a factory with a local app": _GOOD_LIFESPAN
    + "def create_app():\n    application = FastAPI(lifespan=lifespan)\n"
    + "    application.include_router(router)\n    return application\n\n"
    + "app = create_app()\n",
    "a second app beside the served one": _GOOD_MAIN + "admin = FastAPI()\n",
    "a local named app in another function": _GOOD_MAIN
    + "def helper():\n    app = object()\n    return app\n",
    "a bare annotation before the binding": _GOOD_LIFESPAN
    + "app: FastAPI\napp = FastAPI(lifespan=lifespan)\n",
    "the app configured after it is built": _GOOD_MAIN
    + "app.add_middleware(RequestLoggingMiddleware)\napp.include_router(router)\n",
}


# What each shape above is reported for (a fragment of one of its problems), so no shape
# passes the table for a reason other than its own.
_NO_LIFESPAN = "the served app gets no lifespan"
_NEVER_CALLS = "which never calls lifespan, the function that calls"
_NOT_A_FUNCTION = "not a function app/main.py defines at its top level"
_NOT_FOLLOWED = "where this guard does not follow it"
_NOT_FASTAPI = "not to FastAPI(...), a name bound to one before it"
_IN_A_BLOCK = "inside a block or a target this guard does not follow"
_NOT_BOUND_HOLDER = "which is not a function the top level of app/main.py binds"
_WHY = {
    "no lifespan argument": _NO_LIFESPAN,
    "lifespan=None": _NO_LIFESPAN,
    "a different function": _NEVER_CALLS,
    "an imported lifespan": _NOT_A_FUNCTION,
    "a lambda": _NOT_A_FUNCTION,
    "keyword unpacking": "passes ** to FastAPI(...)",
    "overwritten on the router": _NEVER_CALLS,
    "overwritten with None": _NO_LIFESPAN,
    "router set before the app is built": _NOT_FOLLOWED,
    "overwritten inside a function": _NOT_FOLLOWED,
    "overwritten through an alias of the router": _NOT_FOLLOWED,
    "overwritten in a block": _NOT_FOLLOWED,
    "a factory that drops it": _NO_LIFESPAN,
    "a factory whose local app drops it": _NO_LIFESPAN,
    "a factory that overwrites it": _NEVER_CALLS,
    "a factory with a branch": "create_app returns inside a block",
    "a factory that returns nothing": "create_app, which builds app, has no return",
    "an imported factory": _NOT_FASTAPI,
    "two apps, the served one without it": _NO_LIFESPAN,
    "the one with it mounted on the served one": _NO_LIFESPAN,
    "the served app rebound later": _NO_LIFESPAN,
    "the served app rebound by an import": _NOT_FASTAPI,
    "the served app rebound in a block": _IN_A_BLOCK,
    "the served app rebound in a loop": _IN_A_BLOCK,
    "the served app rebound as a with target": _IN_A_BLOCK,
    "the served app rebound by unpacking": _IN_A_BLOCK,
    "the served app rebound by :=": _IN_A_BLOCK,
    "the served app rebound by a class": "app is bound to class app:, not to FastAPI(...)",
    "an alias rebound in a block before it is used": "binds api inside a block",
    "set on an alias of the app": _NOT_FOLLOWED,
    "a factory whose local app is rebound in a block": "binds application inside a block",
    "a factory that returns another call": "app is bound to build(), " + _NOT_FASTAPI,
    "a factory with a bare return": "create_app, which builds app, returns None",
    "the served app rebound from a function": "rebinds app from a function (global)",
    "the served app built only in a block": "binds no top-level app",
    "no served app": "binds no top-level app",
    "a served app of another class": _NOT_FASTAPI,
    "a wrapper that only names it": "the served app's lifespan is outer, " + _NEVER_CALLS,
    "the lifespan name rebound": _NOT_BOUND_HOLDER,
    "a later def of the same name": _NOT_BOUND_HOLDER,
    "the call in a nested function": "called in inner, " + _NOT_BOUND_HOLDER,
}


def test_main_detector_reports_a_served_app_that_does_not_run_the_lifespan_with_the_call():
    assert _WHY.keys() == _UNBOUND.keys()
    for label, source in _UNBOUND.items():
        problems = main_problems("acl", source)
        assert any(_WHY[label] in problem for problem in problems), (label, problems)
        assert all(problem.startswith("service acl: ") for problem in problems), label


def test_main_detector_accepts_honest_reshapings_of_the_lifespan_binding():
    for label, source in _BOUND.items():
        assert main_problems("acl", source) == [], label


def test_main_detector_says_which_app_lacks_the_lifespan_and_which_function_never_runs():
    assert main_problems("acl", _UNBOUND["no lifespan argument"]) == [
        "service acl: the served app gets no lifespan, so lifespan, which calls "
        "create_all_and_stamp, never runs"
    ]
    assert main_problems("acl", _UNBOUND["a different function"]) == [
        "service acl: the served app's lifespan is other, which never calls lifespan, the "
        "function that calls create_all_and_stamp"
    ]
    assert main_problems("acl", _UNBOUND["an imported lifespan"]) == [
        "service acl: the served app's lifespan is internal_client_lifespan, not a function "
        "app/main.py defines at its top level"
    ]
    [problem] = main_problems("acl", _UNBOUND["overwritten inside a function"])
    assert problem.startswith("service acl: app/main.py line ")
    assert problem.endswith(
        "sets app.router.lifespan_context where this guard does not follow it; set the "
        "lifespan in FastAPI(lifespan=...) or extend the guard"
    )
    assert main_problems("acl", _UNBOUND["no served app"]) == [
        "service acl: app/main.py binds no top-level app, the object `uvicorn app.main:app` serves"
    ]


def _drop_lifespan_keyword(tree: ast.Module) -> int:
    dropped = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "FastAPI":
            kept = [k for k in node.keywords if k.arg != "lifespan"]
            dropped += len(node.keywords) - len(kept)
            node.keywords = kept
    return dropped


def _null_the_schema(tree: ast.Module) -> int:
    nulled = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "create_all_and_stamp":
            for keyword in node.keywords:
                if keyword.arg == "schema":
                    keyword.value = ast.Constant(None)
                    nulled += 1
    return nulled


@pytest.mark.parametrize("name", sorted(compose_schema_services(_base_services())))
def test_each_real_service_is_reported_with_its_lifespan_unbound_or_its_schema_dropped(name):
    # The real app/main.py of every schema-owning service, changed in memory the two
    # ways no unit suite on SQLite can see. Nothing here runs a service's own start-up
    # test; the guard alone must report the change, naming the service.
    source = (SERVICES_DIR / name / "app" / "main.py").read_text()
    assert main_problems(name, source) == []
    for mutate, expected in (
        (_drop_lifespan_keyword, "the served app gets no lifespan"),
        (_null_the_schema, "the call passes schema=None"),
    ):
        tree = ast.parse(source)
        assert mutate(tree) == 1, (name, mutate.__name__)
        problems = main_problems(name, ast.unparse(tree))
        assert any(
            problem.startswith(f"service {name}: ") and expected in problem for problem in problems
        ), (name, mutate.__name__, problems)


def test_fastapi_takes_its_lifespan_by_keyword_only():
    # The guard reads the lifespan from the `lifespan=` keyword of FastAPI(...) and from
    # `app.router.lifespan_context`; no positional form exists in the installed FastAPI.
    import inspect

    from fastapi import FastAPI

    parameter = inspect.signature(FastAPI.__init__).parameters["lifespan"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_env_py_detector():
    good = 'config.set_main_option("sqlalchemy.url", alembic_config_value(settings.database_url))\n'
    assert env_py_problems("acl", good) == []
    assert env_py_problems(
        "acl", 'config.set_main_option("sqlalchemy.url", settings.database_url)\n'
    )
    assert env_py_problems("acl", "config = context.config\n")


def test_the_derivation_sees_a_new_service_on_either_side(tmp_path):
    (tmp_path / "newsvc" / "migrations").mkdir(parents=True)
    (tmp_path / "newsvc" / "migrations" / "env.py").write_text("")
    (tmp_path / "config" / "app").mkdir(parents=True)
    assert chain_services(tmp_path) == {"newsvc"}
    services = {
        "newsvc": {"environment": ["DB_SCHEMA=newsvc"]},
        "config": {"environment": {"POSTGRES_DB": "herd"}},
    }
    assert compose_schema_services(services) == {"newsvc"}


def test_reload_detector_requires_the_absolute_exclude_only_over_a_migrations_mount():
    reload = "uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"
    mounts = ["./services/acl/app:/app/app", "./services/acl/migrations:/app/migrations"]
    excluded = f"{reload} --reload-exclude /app/migrations"
    assert reload_exclude_problems("acl", {"command": excluded, "volumes": mounts}) == []
    assert reload_exclude_problems("acl", {"command": excluded.split(), "volumes": mounts}) == []
    assert (
        reload_exclude_problems(
            "acl",
            {"command": f"{reload} --reload-exclude=/app/migrations/", "volumes": mounts},
        )
        == []
    )
    # No mount of the migrations, a named volume, or no reloader: nothing to exclude.
    assert reload_exclude_problems("acl", {"command": reload, "volumes": mounts[:1]}) == []
    assert (
        reload_exclude_problems("acl", {"command": reload, "volumes": ["data:/app/migrations"]})
        == []
    )
    assert reload_exclude_problems("acl", {"command": None, "volumes": mounts}) == []
    assert reload_exclude_problems("acl", None) == []
    broken = {
        "no exclude": {"command": reload, "volumes": mounts},
        "relative exclude": {"command": f"{reload} --reload-exclude migrations", "volumes": mounts},
        "other directory": {"command": f"{reload} --reload-exclude /app/app", "volumes": mounts},
        "whole service mounted": {"command": reload, "volumes": ["./services/acl:/app"]},
        "long syntax": {
            "command": reload,
            "volumes": [
                {"type": "bind", "source": "./services/acl/migrations", "target": "/app/migrations"}
            ],
        },
    }
    for label, spec in broken.items():
        problems = reload_exclude_problems("acl", spec)
        assert len(problems) == 1 and "--reload-exclude /app/migrations" in problems[0], label


def test_uvicorn_ignores_an_absolute_excluded_directory_and_not_a_relative_one(
    tmp_path, monkeypatch
):
    # The reload check above demands an absolute path because of this behavior of the
    # installed uvicorn's watchfiles filter (the image installs uvicorn[standard]).
    from uvicorn.config import Config
    from uvicorn.supervisors.watchfilesreload import FileFilter

    (tmp_path / "app").mkdir()
    (tmp_path / "migrations" / "versions").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    revision = tmp_path / "migrations" / "versions" / "0099_new.py"
    module = tmp_path / "app" / "main.py"

    def reload_filter(exclude: str) -> FileFilter:
        return FileFilter(
            Config("app.main:app", reload=True, reload_excludes=[exclude], log_config=None)
        )

    absolute = reload_filter(str(tmp_path / "migrations"))
    assert absolute(revision) is False
    assert absolute(module) is True
    assert reload_filter("migrations")(revision) is True
