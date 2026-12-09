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
  `command`, and the last `CMD` of its Dockerfile starts `uvicorn app.main:app`; a
  `command` in `docker-compose.override.yml` starts `uvicorn app.main:app` too (so the
  lifespan that holds the upgrade is what runs before `/health` can answer); neither
  passes uvicorn `--lifespan off` (as two words or as `--lifespan=off`). The Dockerfile
  is read with each line ending in `\\` joined to the next, comment lines dropped, and
  an instruction's keyword matched in any case after any leading whitespace;
- uvicorn reads the `UVICORN_LIFESPAN` environment variable as `--lifespan` (pinned
  against the installed uvicorn below): the service's `environment` in either compose
  file, and every `ENV` of its Dockerfile, either leave it unset or set it to `auto` or
  `on`, which a compose file must quote: YAML reads an unquoted `on` or `off` as a
  boolean, and a boolean is reported with the advice to quote the value. Any other
  value is reported, a value compose interpolates or takes from the host included,
  since the guard cannot read what it resolves to;
- its `app/main.py` holds exactly one call of `create_all_and_stamp`, awaited directly
  where it is made (`await create_all_and_stamp(...)`: a call never awaited never runs,
  and one handed to another function, such as `asyncio.create_task`, `gather`,
  `shield`, or `wait_for`, is not followed), passing `schema=settings.db_schema`,
  `service="<the compose service name>"`,
  and `migrate=settings.db_migrate_on_start` (issue #1867 for `schema`: the services'
  own suites run on SQLite, which has no schemas, so a call that drops it passes them).
  The innermost function around the call, the holder, is an `async def` of any name;
  the call ends, in the file, before every `yield` of the holder starts (one after a
  yield runs when the app shuts down; a `yield` inside the call's own arguments is
  reported too), and the holder is the function the module's top level binds that
  name to at its end: a top-level def binds it, and any later binding of the name in
  the module's scope (see below), in a block or not, unbinds it;
- the app those commands serve, the top-level `app` of `app/main.py`, gets as its
  lifespan the holder, or a top-level function that enters the holder: calls it by
  bare name as an `async with` item, as the argument of an awaited
  `enter_async_context(...)` call (`await stack.enter_async_context(...)`; one not
  awaited, or handed to another function, never enters it), or as a `return` value,
  in its own body (not a nested function's) and before every `yield` of its own,
  directly or through other top-level functions it enters the same way (issue #1867:
  an app built without the lifespan starts with no schema step at all). A call that
  only builds the context manager (a bare statement, a value stored or awaited) does
  not count. `app` is resolved through straight-line
  top-level statements in order, the last binding winning: bound to `FastAPI(...)` (or
  `<module>.FastAPI(...)`), its lifespan is the `lifespan=` keyword, none when absent
  or `None`; bound to a name, it is what that name holds after the statements before
  it in the same scope (a name none of them binds is reported); bound to a call of a
  top-level function (a factory), it is what each `return` directly in that function's
  body gives, read the same way over the statements before that `return`, where a
  return value may be `FastAPI(...)` or a name but not another call (a call of a
  top-level function included). A later straight-line
  `<name>.router.lifespan_context = <x>` in the same scope sets the lifespan to `<x>`.
  FastAPI takes `lifespan` by keyword only (pinned against the installed FastAPI
  below), so no positional form exists, and an explicit `lifespan=` cannot be replaced
  by `**` unpacking beside it (Python refuses a repeated keyword), so
  `FastAPI(**extra, lifespan=...)` is read;
- its `migrations/env.py` sets `sqlalchemy.url` to
  `alembic_config_value(settings.database_url)`, the escape Alembic's ConfigParser
  needs for a percent-encoded URL;
- a `docker-compose.override.yml` entry whose command runs `uvicorn --reload` and
  which bind-mounts a host directory at the image's `/app/migrations` or at a parent
  of it passes `--reload-exclude /app/migrations` (absolute; uvicorn's watcher
  ignores a relative excluded directory, which the last test here pins against the
  installed uvicorn), so saving a revision file does not restart the service, whose
  start would apply the revision as it stands.

A binding, for the `app/main.py` checks above, is anything that binds a name in the
scope being read: an assignment, augmented assignment, or `:=` target, a `for`,
`with`, or `except ... as` target, an import (of the name itself, `as` the name, or of
a dotted name whose first part is the name), a def or class, or a `match` capture;
including in a decorator, a default value, or an annotation of a nested function, but
not in a nested function, class, or lambda body, nor a comprehension's own target,
which binds only inside the comprehension. A star import (`from <module> import *`)
can bind any name: one at the top level unbinds every function the top level bound
before it (so the holder, and a wrapper, must be defined after the last one; when one
is what unbound the holder or the function given as the lifespan, the message names
its line and says to define that function after the last star import), one in a
block is reported, and one at the top level after a binding of a name `app` is
resolved through, with no binding of that name after it, is reported. The services'
own star imports of their models come after their imports and before every def and
every binding of `app`, and are read that way.

Reported as not followed, rather than read, each with what to do (build the app as
`app = FastAPI(..., lifespan=<the holder>)`, or extend the guard): `**` unpacking into
`FastAPI(...)` with no explicit `lifespan=`; a `lifespan_context` set anywhere else
(inside a function, in a block, on another object such as an alias of the router, or
before the name is bound); a binding of a name being resolved inside a block or as a
target (for `app`, anywhere in the module's scope; for a name `app` is resolved
through, in the statements before that point); a star import as above; a `global app` in a
function; a factory `return` inside a block, even when every return passes the
lifespan; `app` bound to anything else (an import, a class, another call, or a
factory that returns another call); a lifespan given as anything but the name of a
top-level function (a lambda, a call, an imported name); a wrapper that does not
enter the holder in one of the three ways above; and a lifespan given only to an
`APIRouter(...)`: FastAPI passes an included router's lifespan on to the app, but the
guard does not follow `include_router`, so an app with no lifespan of its own is
reported, saying so when a call of `APIRouter` in the module passes `lifespan=`.

The detector tests at the bottom feed each check a broken input that must be
reported and an honest variation that must pass.

Limits. Not seen: whether the lifespan reaches the call (an early `return` or a
branch around it; an entering of the holder on a branch the lifespan never takes still
counts), and run order beyond source order (the yield checks compare positions in the
file; a loop is not unrolled); what `settings.db_migrate_on_start` resolves to at run
time (an `.env` or config.json value); compose files outside this repository or passed
with `-f`, an override file other than `docker-compose.override.yml`, an `env_file`,
an `entrypoint` that runs something before the `CMD`, and whether the healthcheck's
probe reaches the service's own port. Of the served app's lifespan: nothing outside
`app/main.py` is read (an imported function that patches `app` is not seen); the name
`FastAPI` and `create_all_and_stamp` are trusted (a local def or class of either
name, or a star import that could rebind it, is not looked at), and so is what a
decorator does to the function it decorates; a name inside a
function is taken to be the top-level function of that name even where a parameter or
a local shadows it; calls are followed only by a bare name (`f(...)`), not through an
attribute, a `functools.partial`, or a lambda; a `global` statement for any name but
`app` is not looked for; nor are a binding or a lifespan set through `setattr`,
`globals()`, `exec`, or a write through `vars()` or `__dict__`, a `del` of a name,
`app.router` replaced, a middleware that does not pass the ASGI `lifespan` scope on,
uvicorn's `--factory` and `--app-dir` options, and whether the function given as the
lifespan has the form Starlette expects (an `@asynccontextmanager`). A
`return <holder>(app)` is counted as entering the holder whatever kind of function
returns it (in an `async def` or a generator it fails at start instead of handing the
holder on). Of a Dockerfile: a `# escape=` directive, the body of a heredoc, and a
continuation that splits a word (read here as two words) are not read as Docker reads
them; an `ENV` in a stage before the last is counted, and one in the base image is not
seen. Of the compose files: `extends:` is not read. The reload check
takes the image's migrations directory to be `/app/migrations` (each Dockerfile's
`WORKDIR /app` and its `COPY` to `migrations/`) without reading the Dockerfile; it
counts a short-syntax volume as a bind mount when its source starts with `.`, `/`, or
`~`, and a long-syntax one when its `type` is `bind`; it reads the override's
`command` only, so a reloader started some other way is not seen.
"""

from __future__ import annotations

import ast
import re
import shlex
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
# The environment variable uvicorn reads as --lifespan, and the values that run it.
LIFESPAN_ENV = "UVICORN_LIFESPAN"
LIFESPAN_RUNS = ("on", "auto")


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


def _lifespan_env_values(environment) -> list[object]:
    """Each value a compose `environment` (a mapping or a list) gives UVICORN_LIFESPAN;
    None for an entry with no value, which compose takes from the host."""
    if isinstance(environment, dict):
        return [environment[LIFESPAN_ENV]] if LIFESPAN_ENV in environment else []
    values: list[object] = []
    for item in environment or []:
        key, equals, value = str(item).partition("=")
        if key == LIFESPAN_ENV:
            values.append(value if equals else None)
    return values


def _lifespan_env_problems(name: str, where: str, values: list[object]) -> list[str]:
    problems = []
    for value in values:
        if isinstance(value, bool):
            # Which parser wins for an unquoted `off` cannot be known here, so a boolean
            # is reported whichever it is, with the advice that settles it.
            problems.append(
                f"service {name}: {where} sets {LIFESPAN_ENV} to the boolean {value!r}: "
                "YAML reads an unquoted on or off as a boolean; quote the value, and only "
                "'on' or 'auto' run the lifespan"
            )
        elif value not in LIFESPAN_RUNS:
            problems.append(
                f"service {name}: {where} sets {LIFESPAN_ENV} to {value!r}; uvicorn reads "
                "it as --lifespan, and only 'on' or 'auto' run the lifespan"
            )
    return problems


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
    problems += _lifespan_env_problems(
        name, "docker-compose.yml", _lifespan_env_values(spec.get("environment"))
    )
    problems += _lifespan_env_problems(
        name,
        "docker-compose.override.yml",
        _lifespan_env_values((override_spec or {}).get("environment")),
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


def _dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """Each instruction of a Dockerfile as (KEYWORD, arguments): a line ending in a
    backslash is joined to the next, comment lines are dropped (inside a continued
    instruction too, as is an empty line there), and the keyword is upper-cased after
    any leading whitespace."""
    instructions = []
    pending = ""
    for line in text.splitlines():
        if line.strip().startswith("#") or (pending and not line.strip()):
            continue
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        words = (pending + line).split(None, 1)
        pending = ""
        if words:
            instructions.append((words[0].upper(), words[1] if len(words) > 1 else ""))
    words = pending.split(None, 1)
    if words:
        instructions.append((words[0].upper(), words[1] if len(words) > 1 else ""))
    return instructions


def _env_instruction_pairs(arguments: str) -> list[tuple[str, str]]:
    """The (key, value) pairs of an ENV instruction, in its `KEY=value ...` form or its
    older `KEY value` form."""
    words = shlex.split(arguments)
    if words and "=" not in words[0]:
        return [(words[0], " ".join(words[1:]))]
    return [(key, value) for key, _, value in (word.partition("=") for word in words)]


def dockerfile_problems(name: str, dockerfile_text: str) -> list[str]:
    instructions = _dockerfile_instructions(dockerfile_text)
    problems = []
    for keyword, arguments in instructions:
        if keyword != "ENV":
            continue
        try:
            pairs = _env_instruction_pairs(arguments)
        except ValueError:
            problems.append(f"service {name}: its Dockerfile ENV is not readable ({arguments!r})")
            continue
        problems += _lifespan_env_problems(
            name, "its Dockerfile ENV", [value for key, value in pairs if key == LIFESPAN_ENV]
        )
    commands = [arguments for keyword, arguments in instructions if keyword == "CMD"]
    if not commands:
        return [*problems, f"service {name}: its Dockerfile has no CMD"]
    last = commands[-1].strip()
    try:
        words = ast.literal_eval(last) if last.startswith("[") else last.split()
    except (ValueError, SyntaxError):
        return [*problems, f"service {name}: its Dockerfile CMD is not readable ({last!r})"]
    if not _UVICORN.match(" ".join(words)):
        problems.append(f"service {name}: its Dockerfile CMD does not start uvicorn app.main:app")
    elif _lifespan_off(words):
        problems.append(f"service {name}: its Dockerfile CMD runs uvicorn with --lifespan off")
    return problems


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _outer_parts(node: ast.AST) -> list[ast.AST]:
    """The parts of a function, class, or lambda that run in the scope around it: its
    decorators, default values, and annotations, or a class's bases and keywords."""
    parts: list[ast.AST] = list(getattr(node, "decorator_list", []))
    if isinstance(node, ast.ClassDef):
        return parts + node.bases + node.keywords
    assert isinstance(node, _Function | ast.Lambda)
    arguments = node.args
    parts += arguments.defaults + [d for d in arguments.kw_defaults if d is not None]
    if isinstance(node, _Function):
        every = arguments.posonlyargs + arguments.args + arguments.kwonlyargs
        every += [a for a in (arguments.vararg, arguments.kwarg) if a is not None]
        parts += [a.annotation for a in every if a.annotation is not None]
        parts += [node.returns] if node.returns is not None else []
    return parts


def _walk_scope(statements: list[ast.stmt]):
    """Every node of `statements` that runs in their scope: not inside the body of a
    nested function, class, or lambda (its decorators, defaults, and annotations are
    walked), nor a comprehension's own target, which binds only inside it."""
    todo: list[ast.AST] = list(statements)
    while todo:
        node = todo.pop()
        yield node
        if isinstance(node, _SCOPES):
            todo.extend(_outer_parts(node))
        elif isinstance(node, ast.comprehension):
            todo.extend([node.iter, *node.ifs])
        else:
            todo.extend(ast.iter_child_nodes(node))


def _is_star_import(node: ast.AST) -> bool:
    return isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names)


def _names_bound_by(node: ast.AST) -> list[str]:
    """The names `node` itself binds in the scope it runs in. A star import binds names
    no reading of the file can know; it gives none here, and each caller treats it as a
    binding of every name (`_is_star_import`)."""
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return [node.id]
    if isinstance(node, ast.Import | ast.ImportFrom):
        return [(a.asname or a.name).split(".")[0] for a in node.names if a.name != "*"]
    if isinstance(node, _Function | ast.ClassDef):
        return [node.name]
    if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
        return [node.name] if node.name else []
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    return []


def _is_fastapi(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return getattr(func, "id", None) == "FastAPI" or getattr(func, "attr", None) == "FastAPI"


def _top_level_functions(
    tree: ast.Module, unbound_by_star: dict[str, ast.ImportFrom] | None = None
) -> dict[str, _Function]:
    """The function each name is bound to by the module's top level, at its end.

    A top-level def binds its name; any later binding of the name in the module's
    scope by anything else (`_names_bound_by`: an assignment, an import, a class, a
    def in a block, a loop, `with`, or `except` target, a `match` capture, in a block
    or not) unbinds it here, and a later star import unbinds every name. When given,
    `unbound_by_star` is filled with each name a top-level def bound that a later star
    import unbinds, nothing binding it again after, and that star import.
    """
    bound: dict[str, _Function] = {}
    starred = unbound_by_star if unbound_by_star is not None else {}
    for statement in tree.body:
        for node in _walk_scope([statement]):
            if _is_star_import(node):
                assert isinstance(node, ast.ImportFrom)
                starred.update(dict.fromkeys(bound, node))
                bound.clear()
            for name in _names_bound_by(node):
                bound.pop(name, None)
                starred.pop(name, None)
        if isinstance(statement, _Function):
            bound[statement.name] = statement
    return bound


def _unbound_by_star_text(name: str, star: ast.ImportFrom) -> str:
    """The end of a message about a function a star import after its def unbinds."""
    return (
        f": app/main.py line {star.lineno} runs `{ast.unparse(star)}` after the def of "
        f"{name}, and it can bind any name; define {name} after the last star import, or "
        "extend the guard"
    )


def _before_every_yield(function: _Function, node: ast.AST) -> bool:
    """Whether `node` ends, in the file, before every `yield` in `function`'s own body."""
    end = (node.end_lineno, node.end_col_offset)
    return all(
        end <= (inner.lineno, inner.col_offset)
        for inner in _walk_scope(function.body)
        if isinstance(inner, ast.Yield | ast.YieldFrom)
    )


_ENTER = "enter_async_context"


def _entered_calls(function: _Function) -> list[ast.Call]:
    """The calls by bare name whose result `function` itself runs as a context manager,
    before every `yield` of its own: an `async with` item, the argument of an awaited
    `enter_async_context(...)` call (one not awaited where it is made never enters it),
    or a `return` value (its caller enters it)."""
    found: list[ast.AST | None] = []
    for node in _walk_scope(function.body):
        if isinstance(node, ast.AsyncWith):
            found += [item.context_expr for item in node.items]
        elif (
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "attr", None) == _ENTER
        ):
            found += node.value.args
        elif isinstance(node, ast.Return):
            found.append(node.value)
    return [
        call
        for call in found
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and _before_every_yield(function, call)
    ]


def _reaches(start: _Function, target: _Function, functions: dict[str, _Function]) -> bool:
    """Whether `start` is `target` or enters it (`_entered_calls`), directly or through
    functions of the top level it enters the same way."""
    seen: set[int] = set()
    todo = [start]
    while todo:
        function = todo.pop()
        if function is target:
            return True
        if id(function) in seen:
            continue
        seen.add(id(function))
        for call in _entered_calls(function):
            if call.func.id in functions:
                todo.append(functions[call.func.id])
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
    elif isinstance(statement, ast.Import | ast.ImportFrom | _Function | ast.ClassDef):
        if name in _names_bound_by(statement):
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


_NOT_FOLLOWED = "which this guard does not follow"


def _what_to_do(holder_name: str) -> str:
    """The end of every message about a shape the guard does not follow."""
    return f"; build the app as `app = FastAPI(..., lifespan={holder_name})` or extend the guard"


class _ServedApp:
    """Which lifespans the app `uvicorn app.main:app` serves can end up with.

    `lifespans` holds one entry per way the module can build the served app (one, or
    one per `return` of a factory): the expression the lifespan is set to last, or None
    when it is never set. `followed` holds the binding and `lifespan_context` target
    nodes the resolution read, so anything else that binds the same name, or sets a
    `lifespan_context`, is reported as not followed.
    """

    def __init__(self, tree: ast.Module, functions: dict[str, _Function], holder_name: str) -> None:
        self.functions = functions
        self.what_to_do = _what_to_do(holder_name)
        self.followed: set[int] = set()
        self.problems: list[str] = []
        resolved = self._in_scope(tree.body, SERVED, factory=None)
        self.lifespans: list[ast.expr | None] = resolved if resolved is not None else []
        if resolved is None:
            self.problems.append(
                f"app/main.py binds no top-level {SERVED}, the object "
                f"`uvicorn app.main:{SERVED}` serves"
            )
        # A straight-line star import is read in order by _in_scope; one in a block
        # could bind any name there.
        for node in _walk_scope(tree.body):
            if _is_star_import(node) and node not in tree.body:
                self.not_followed(
                    f"app/main.py line {node.lineno} runs `{ast.unparse(node)}` inside a "
                    f"block, and it can bind any name, {_NOT_FOLLOWED}"
                )
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "lifespan_context"
                and isinstance(node.ctx, ast.Store)
                and id(node) not in self.followed
            ):
                self.not_followed(
                    f"app/main.py line {node.lineno} sets {ast.unparse(node)} where this "
                    "guard does not follow it"
                )
            elif isinstance(node, ast.Global) and SERVED in node.names:
                self.not_followed(
                    f"app/main.py line {node.lineno} rebinds {SERVED} from a function "
                    f"(global), {_NOT_FOLLOWED}"
                )

    def not_followed(self, text: str) -> None:
        self.problems.append(text + self.what_to_do)

    def _in_scope(
        self, statements: list[ast.stmt], name: str, *, factory: _Function | None
    ) -> list[ast.expr | None] | None:
        """The lifespans of what `name` holds after `statements`, read in order; None
        when no straight-line statement among them binds it. `factory` is the function
        whose body `statements` are, or None at the top level."""
        current: list[ast.expr | None] | None = None
        # A straight-line star import after `name` is bound, with no binding after it.
        star: ast.stmt | None = None
        for node in _walk_scope(statements):
            # A bare annotation (`app: FastAPI`) binds nothing.
            if isinstance(node, ast.AnnAssign) and node.value is None:
                self.followed.add(id(node.target))
        for index, statement in enumerate(statements):
            if _is_star_import(statement):
                star = star or (statement if current is not None else None)
                continue
            value = _binding(statement, name)
            if value is not None:
                star = None
                if value is statement:
                    self.followed.add(id(statement))
                else:
                    targets = (
                        statement.targets
                        if isinstance(statement, ast.Assign)
                        else [statement.target]
                    )
                    self.followed.update(id(t) for t in targets if isinstance(t, ast.Name))
                current = self._of_value(value, statements[:index], factory)
                continue
            target = _router_lifespan_target(statement, name)
            if target is not None and current is not None:
                self.followed.add(id(target))
                current = [statement.value]
        for node in _walk_scope(statements):
            if name in _names_bound_by(node) and id(node) not in self.followed:
                self.not_followed(
                    f"app/main.py line {node.lineno} binds {name} inside a block or as a "
                    f"target, {_NOT_FOLLOWED}"
                )
        if star is not None:
            self.not_followed(
                f"app/main.py line {star.lineno} runs `{ast.unparse(star)}` after {name} is "
                f"bound, and it can bind any name, {_NOT_FOLLOWED}"
            )
        return current

    def _of_value(
        self, value: ast.AST, earlier: list[ast.stmt], factory: _Function | None
    ) -> list[ast.expr | None]:
        if _is_fastapi(value):
            assert isinstance(value, ast.Call)
            lifespan = _keyword(value, "lifespan")
            if lifespan is None and any(keyword.arg is None for keyword in value.keywords):
                self.not_followed(
                    f"app/main.py line {value.lineno} passes ** to FastAPI(...) with no "
                    f"lifespan=, {_NOT_FOLLOWED}"
                )
                return []
            return [lifespan]
        if isinstance(value, ast.Name):
            resolved = self._in_scope(earlier, value.id, factory=factory)
            if resolved is not None:
                return resolved
        elif (
            factory is None
            and isinstance(value, ast.Call)
            and getattr(value.func, "id", None) in self.functions
        ):
            return self._of_factory(self.functions[value.func.id])
        shown = ast.unparse(value).splitlines()[0]
        if factory is None:
            self.not_followed(
                f"{SERVED} is bound to {shown}, {_NOT_FOLLOWED} (it reads FastAPI(...), a "
                "name bound to one before it, or a call of a top-level function of "
                "app/main.py that returns one)"
            )
        else:
            self.not_followed(
                f"{SERVED} is bound to a call of {factory.name}, which returns {shown}, "
                f"{_NOT_FOLLOWED} (it reads a return of FastAPI(...) or of a name bound to "
                "one before that return)"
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
            self.not_followed(
                f"app/main.py line {node.lineno}: {factory.name} returns inside a block, "
                f"{_NOT_FOLLOWED}"
            )
        if not direct:
            self.problems.append(f"{factory.name}, which builds {SERVED}, has no return")
        for statement in direct:
            index = factory.body.index(statement)
            if statement.value is None:
                self.problems.append(f"{factory.name}, which builds {SERVED}, returns None")
            else:
                lifespans += self._of_value(statement.value, factory.body[:index], factory)
        return lifespans


def _router_lifespan_line(tree: ast.Module) -> int | None:
    """The line of the first `APIRouter(...)` call in the module that passes `lifespan=`."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and "APIRouter" in (getattr(node.func, "id", None), getattr(node.func, "attr", None))
            and _keyword(node, "lifespan") is not None
        ):
            return node.lineno
    return None


def served_lifespan_problems(tree: ast.Module, holder: _Function) -> list[str]:
    """Why the served app might start without running `holder` (empty when it cannot)."""
    unbound_by_star: dict[str, ast.ImportFrom] = {}
    functions = _top_level_functions(tree, unbound_by_star)
    if functions.get(holder.name) is not holder:
        star = unbound_by_star.get(holder.name)
        return [
            f"create_all_and_stamp is called in {holder.name}, which is not a function the "
            "top level of app/main.py binds that name to"
            + (_unbound_by_star_text(holder.name, star) if star is not None else "")
        ]
    served = _ServedApp(tree, functions, holder.name)
    what_to_do = _what_to_do(holder.name)
    problems = list(served.problems)
    for lifespan in served.lifespans:
        if lifespan is None or (isinstance(lifespan, ast.Constant) and lifespan.value is None):
            router_line = _router_lifespan_line(tree)
            if router_line is not None:
                problems.append(
                    "the served app gets no lifespan of its own; the lifespan given to "
                    f"APIRouter(...) on line {router_line} reaches it only through "
                    f"include_router, {_NOT_FOLLOWED}{what_to_do}"
                )
            else:
                problems.append(
                    f"the served app gets no lifespan, so {holder.name}, which calls "
                    "create_all_and_stamp, never runs"
                )
        elif isinstance(lifespan, ast.Name) and lifespan.id in unbound_by_star:
            problems.append(
                f"the served app's lifespan is {lifespan.id}, which is not a function the "
                "top level of app/main.py binds that name to"
                + _unbound_by_star_text(lifespan.id, unbound_by_star[lifespan.id])
            )
        elif not (isinstance(lifespan, ast.Name) and lifespan.id in functions):
            problems.append(
                f"the served app's lifespan is {ast.unparse(lifespan)}, not a function "
                f"app/main.py defines at its top level{what_to_do}"
            )
        elif not _reaches(functions[lifespan.id], holder, functions):
            problems.append(
                f"the served app's lifespan is {lifespan.id}, which never enters "
                f"{holder.name}, the function that calls create_all_and_stamp (as an "
                "`async with` item, the argument of an awaited enter_async_context(...), "
                f"or a return value, before a yield){what_to_do}"
            )
    return problems


def main_problems(name: str, source: str) -> list[str]:
    tree = ast.parse(source)
    calls: list[tuple[ast.Call, _Function | None, ast.AST]] = []

    def visit(node: ast.AST, function: _Function | None) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, _Function) else function
            if isinstance(child, ast.Call):
                func = child.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if called == "create_all_and_stamp":
                    calls.append((child, function, node))
            visit(child, inner)

    visit(tree, None)
    if len(calls) != 1:
        return [f"service {name}: app/main.py calls create_all_and_stamp {len(calls)} times"]
    call, holder, parent = calls[0]
    problems = []
    if not isinstance(parent, ast.Await):
        problems.append(
            f"service {name}: the call of create_all_and_stamp is not awaited directly "
            "where it is made; the guard requires `await create_all_and_stamp(...)` there "
            "(a call never awaited never runs, and one handed to another function is not "
            "followed)"
        )
    if not isinstance(holder, ast.AsyncFunctionDef):
        problems.append(f"service {name}: create_all_and_stamp is called outside an async def")
    else:
        if not _before_every_yield(holder, call):
            problems.append(
                f"service {name}: create_all_and_stamp is called after a yield of "
                f"{holder.name}, so it runs when the app shuts down, not before it serves"
            )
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

_CALL = (
    "create_all_and_stamp(engine, Base.metadata, schema=settings.db_schema,"
    ' service="acl", migrate=settings.db_migrate_on_start)'
)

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


def _served_by(lifespan: str) -> str:
    return f"\napp = FastAPI(lifespan={lifespan})\n"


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


def _env_says(where: str, value: object) -> list[str]:
    return [
        f"service acl: {where} sets {LIFESPAN_ENV} to {value!r}; uvicorn reads it as "
        "--lifespan, and only 'on' or 'auto' run the lifespan"
    ]


def test_compose_detector_reports_the_lifespan_turned_off_through_the_environment():
    base_env = _GOOD_SPEC["environment"]

    def with_base(value) -> list[str]:
        spec = {**_GOOD_SPEC, "environment": {**base_env, LIFESPAN_ENV: value}}
        return compose_problems("acl", spec, None)

    def with_override(environment) -> list[str]:
        return compose_problems("acl", _GOOD_SPEC, {"environment": environment})

    # A value compose interpolates, or takes from the host (no value), cannot be read.
    for value in ("off", "${UVICORN_LIFESPAN:-off}", None):
        assert with_base(value) == _env_says("docker-compose.yml", value), value
        assert with_override({LIFESPAN_ENV: value}) == _env_says(
            "docker-compose.override.yml", value
        ), value
    for entry, value in (
        (f"{LIFESPAN_ENV}=off", "off"),
        (f"{LIFESPAN_ENV}=${{UVICORN_LIFESPAN:-off}}", "${UVICORN_LIFESPAN:-off}"),
        (LIFESPAN_ENV, None),
    ):
        assert with_override(["LOG_LEVEL=info", entry]) == _env_says(
            "docker-compose.override.yml", value
        ), entry
    for value in LIFESPAN_RUNS:
        assert with_base(value) == [], value
        assert with_override({LIFESPAN_ENV: value}) == [], value
        assert with_override([f"{LIFESPAN_ENV}={value}"]) == [], value
    assert with_override({"UVICORN_LIFESPAN_X": "off", "LOG_LEVEL": "off"}) == []
    assert with_override(["UVICORN_LIFESPAN_X=off", "LOG_LEVEL=off"]) == []
    # YAML reads an unquoted on or off as a boolean: reported either way, with the
    # advice to quote it; quoted, `on` passes.
    for written, boolean in (("on", True), ("off", False)):
        [environment] = yaml.safe_load(f"- {LIFESPAN_ENV}: {written}\n")
        assert environment == {LIFESPAN_ENV: boolean}
        for where, problems in (
            ("docker-compose.yml", with_base(boolean)),
            ("docker-compose.override.yml", with_override(environment)),
        ):
            assert problems == [
                f"service acl: {where} sets {LIFESPAN_ENV} to the boolean {boolean!r}: YAML "
                "reads an unquoted on or off as a boolean; quote the value, and only 'on' or "
                "'auto' run the lifespan"
            ], (written, where)
    [quoted] = yaml.safe_load(f"- {LIFESPAN_ENV}: 'on'\n")
    assert with_override(quoted) == []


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


# Each Dockerfile here must give exactly `off` above: the instruction is read the way
# Docker reads it (a continued line, a comment inside it, a keyword in any case, leading
# whitespace), and the last CMD is the one that runs.
_DOCKERFILE_OFF = {
    "a continued shell form": "CMD uvicorn app.main:app \\\n    --lifespan off\n",
    "a continued exec form": 'CMD ["uvicorn", "app.main:app", \\\n    "--lifespan", "off"]\n',
    "a comment inside the continuation": "CMD uvicorn app.main:app \\\n# off\n  --lifespan off\n",
    "an empty line inside the continuation": "CMD uvicorn app.main:app \\\n\n  --lifespan off\n",
    "a lower-case keyword, last": 'CMD ["uvicorn", "app.main:app"]\ncmd uvicorn app.main:app'
    " --lifespan off\n",
    "an indented keyword, last": 'CMD ["uvicorn", "app.main:app"]\n  CMD ["uvicorn",'
    ' "app.main:app", "--lifespan", "off"]\n',
    "a continuation that ends the file": "CMD uvicorn app.main:app --lifespan \\\n  off \\",
}

_DOCKERFILE_HONEST = {
    "a continued form that leaves it on": "CMD uvicorn app.main:app \\\n    --port 8000\n",
    "an off in a comment after the CMD": 'CMD ["uvicorn", "app.main:app"]\n# CMD ["uvicorn",'
    ' "app.main:app", "--lifespan", "off"]\n',
    "an earlier CMD replaced by the last": "CMD uvicorn app.main:app --lifespan off\n"
    'CMD ["uvicorn", "app.main:app"]\n',
    "the build stamp ENV": "ENV HERD_BUILD=${HERD_BUILD} HERD_BUILD_DATE=${HERD_BUILD_DATE}\n"
    'CMD ["uvicorn", "app.main:app"]\n',
    "ENV turning it on": 'ENV UVICORN_LIFESPAN=on\nCMD ["uvicorn", "app.main:app"]\n',
    "ENV in the older form, auto": 'ENV UVICORN_LIFESPAN auto\nCMD ["uvicorn", "app.main:app"]\n',
}

_DOCKERFILE_ENV_OFF = {
    "KEY=value": "ENV UVICORN_LIFESPAN=off\n",
    "the older KEY value form": "ENV UVICORN_LIFESPAN off\n",
    "beside another pair": "ENV LOG_LEVEL=info UVICORN_LIFESPAN=off\n",
    "quoted": 'ENV UVICORN_LIFESPAN="off"\n',
    "a lower-case keyword": "env UVICORN_LIFESPAN=off\n",
    "continued": "ENV LOG_LEVEL=info \\\n    UVICORN_LIFESPAN=off\n",
    # Every ENV counts, not only the last.
    "the first of two ENV lines": "ENV UVICORN_LIFESPAN=off\nENV LOG_LEVEL=info\n",
}


def test_dockerfile_detector_reads_instructions_the_way_docker_does():
    off = "service acl: its Dockerfile CMD runs uvicorn with --lifespan off"
    for label, text in _DOCKERFILE_OFF.items():
        assert dockerfile_problems("acl", text) == [off], label
    for label, text in _DOCKERFILE_HONEST.items():
        assert dockerfile_problems("acl", text) == [], label


def test_dockerfile_detector_reports_the_lifespan_turned_off_through_env():
    cmd = 'CMD ["uvicorn", "app.main:app"]\n'
    for label, text in _DOCKERFILE_ENV_OFF.items():
        assert dockerfile_problems("acl", text + cmd) == _env_says("its Dockerfile ENV", "off"), (
            label
        )
    assert dockerfile_problems("acl", "ENV UVICORN_LIFESPAN='off\n" + cmd) == [
        'service acl: its Dockerfile ENV is not readable ("UVICORN_LIFESPAN=\'off")'
    ]


def test_uvicorn_reads_its_lifespan_mode_from_the_environment(monkeypatch):
    # The environment checks above rely on this behavior of the installed uvicorn: its
    # command reads every option from a UVICORN_<OPTION> variable, and `off` is the only
    # lifespan mode beside the two that run it.
    from uvicorn.config import LIFESPAN
    from uvicorn.main import main

    assert set(LIFESPAN) - set(LIFESPAN_RUNS) == {"off"}
    monkeypatch.delenv(LIFESPAN_ENV, raising=False)
    assert main.make_context("uvicorn", ["app.main:app"]).params["lifespan"] == "auto"
    monkeypatch.setenv(LIFESPAN_ENV, "off")
    assert main.make_context("uvicorn", ["app.main:app"]).params["lifespan"] == "off"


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


_NOT_AWAITED = (
    "service acl: the call of create_all_and_stamp is not awaited directly where it is "
    "made; the guard requires `await create_all_and_stamp(...)` there (a call never "
    "awaited never runs, and one handed to another function is not followed)"
)
_AFTER_A_YIELD = (
    "service acl: create_all_and_stamp is called after a yield of lifespan, so it runs "
    "when the app shuts down, not before it serves"
)


def test_main_detector_requires_the_call_awaited_before_every_yield():
    holder = "@asynccontextmanager\nasync def lifespan(app):\n"
    served = _served_by("lifespan")
    shapes = {
        "not awaited": (holder + f"    {_CALL}\n    yield\n", [_NOT_AWAITED]),
        "handed to a task": (
            holder + f"    task = asyncio.create_task({_CALL})\n    yield\n",
            [_NOT_AWAITED],
        ),
        # These three do run the call before the yield; the guard does not follow a
        # call handed to another function, and its message says what it requires.
        "awaited through wait_for": (
            holder + f"    await asyncio.wait_for({_CALL}, 30)\n    yield\n",
            [_NOT_AWAITED],
        ),
        "awaited through gather": (
            holder + f"    await asyncio.gather({_CALL})\n    yield\n",
            [_NOT_AWAITED],
        ),
        "awaited through shield": (
            holder + f"    await asyncio.shield({_CALL})\n    yield\n",
            [_NOT_AWAITED],
        ),
        "after the yield": (holder + f"    yield\n    await {_CALL}\n", [_AFTER_A_YIELD]),
        # The call ends after the yield in its own arguments starts.
        "a yield inside the call's own arguments": (
            holder + f"    await {_CALL.replace('engine, ', 'engine, (yield), ')}\n",
            [_AFTER_A_YIELD],
        ),
        "in a finally after the yield": (
            holder + f"    try:\n        yield\n    finally:\n        await {_CALL}\n",
            [_AFTER_A_YIELD],
        ),
        "after a yield in a block": (
            holder + f"    if DEBUG:\n        yield\n    await {_CALL}\n    yield\n",
            [_AFTER_A_YIELD],
        ),
        "after a yield from": (
            holder + f"    yield from other()\n    await {_CALL}\n",
            [_AFTER_A_YIELD],
        ),
        "neither": (holder + f"    yield\n    {_CALL}\n", [_NOT_AWAITED, _AFTER_A_YIELD]),
    }
    for label, (source, expected) in shapes.items():
        assert main_problems("acl", source + served) == expected, label
    honest = {
        "in a try before the yield": holder
        + f"    try:\n        await {_CALL}\n        yield\n    finally:\n        pass\n",
        "inside an async with before the yield": holder
        + f"    async with internal_client_lifespan():\n        await {_CALL}\n        yield\n",
        "a yield in a nested function before it": holder
        + "    def later():\n        yield\n"
        + f"    await {_CALL}\n    yield\n",
        "through the module": holder + f"    await schema_init.{_CALL}\n    yield\n",
    }
    for label, source in honest.items():
        assert main_problems("acl", source + served) == [], label


# Each shape below must be reported: the app `uvicorn app.main:app` serves would start
# without running the function that calls create_all_and_stamp, or the guard does not
# follow the shape and cannot tell.
_UNBOUND = {
    "no lifespan argument": _GOOD_LIFESPAN + 'app = FastAPI(title="ACL")\n',
    "lifespan=None": _GOOD_LIFESPAN + "app = FastAPI(lifespan=None)\n",
    "a different function": _GOOD_LIFESPAN + _OTHER + "app = FastAPI(lifespan=other)\n",
    "an imported lifespan": _GOOD_LIFESPAN
    + "from herd_common.internal_client import internal_client_lifespan\n"
    + "app = FastAPI(lifespan=internal_client_lifespan)\n",
    "a lambda": _GOOD_LIFESPAN + "app = FastAPI(lifespan=lambda app: lifespan(app))\n",
    "keyword unpacking": _GOOD_LIFESPAN + "app = FastAPI(**{'lifespan': lifespan})\n",
    "keyword unpacking beside other keywords": _GOOD_LIFESPAN
    + "app = FastAPI(title='ACL', **extra)\n",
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
    "only on an included router": _GOOD_LIFESPAN
    + "router = APIRouter(lifespan=lifespan)\napp = FastAPI()\napp.include_router(router)\n",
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
    "a factory whose every branch passes it": _GOOD_LIFESPAN
    + "def create_app(testing=False):\n    if testing:\n"
    + "        return FastAPI(lifespan=lifespan, debug=True)\n"
    + "    return FastAPI(lifespan=lifespan)\n\napp = create_app()\n",
    # Every return directly in a factory's body is read, one after another included.
    "a factory with a second return that drops it": _GOOD_LIFESPAN
    + "def create_app():\n    return FastAPI(lifespan=lifespan)\n    return FastAPI()\n\n"
    + "app = create_app()\n",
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
    "the served app rebound by := in a comprehension": _GOOD_MAIN
    + "apps = [(app := item) for item in (FastAPI(),)]\n",
    "the served app rebound by := in a decorator": _GOOD_MAIN
    + "@register(app := FastAPI())\ndef handler():\n    pass\n",
    "the served app rebound by := in a nested function's annotation": _GOOD_MAIN
    + "def handler(request: (app := FastAPI())):\n    pass\n",
    "the served app rebound by a class": _GOOD_MAIN + "class app:\n    pass\n",
    "the served app rebound by an import in a block": _GOOD_MAIN
    + "if DEBUG:\n    from other import app\n",
    "the package imported in a block": _GOOD_MAIN
    + "if settings.debug:\n    import app.debug_tools\n",
    "the package imported in a try": _GOOD_MAIN
    + "try:\n    import app.extras\nexcept ImportError:\n    pass\n",
    "the served app rebound by a def in a block": _GOOD_MAIN
    + "if DEBUG:\n    def app(scope, receive, send):\n        pass\n",
    "the served app rebound by a class in a block": _GOOD_MAIN
    + "if DEBUG:\n    class app:\n        pass\n",
    "the served app rebound as an except target": _GOOD_MAIN
    + "try:\n    pass\nexcept Exception as app:\n    pass\n",
    "the served app rebound by a match capture": _GOOD_MAIN
    + "match 1:\n    case app:\n        pass\n",
    "the served app rebound by a match star": _GOOD_MAIN
    + "match []:\n    case [*app]:\n        pass\n",
    "the served app rebound by a match mapping rest": _GOOD_MAIN
    + "match {}:\n    case {**app}:\n        pass\n",
    # A star import can bind any name: the holder's, so one after its def unbinds it,
    # and one after a name the served app is resolved through is not followed.
    "a star import at the end": _GOOD_MAIN + "from app.patches import *\n",
    "a star import after the wrapper's def": "@asynccontextmanager\nasync def outer(app):\n"
    + "    async with lifespan(app):\n        yield\n\nfrom app.patches import *\n"
    + _GOOD_LIFESPAN
    + "app = FastAPI(lifespan=outer)\n",
    "a star import in a block": "if DEBUG:\n    from app.patches import *\n" + _GOOD_MAIN,
    "a star import before the router is set": "app = FastAPI()\nfrom app.patches import *\n"
    + _GOOD_LIFESPAN
    + "app.router.lifespan_context = lifespan\n",
    "a star import after an alias is bound": "api = FastAPI()\nfrom app.patches import *\n"
    + _GOOD_LIFESPAN
    + "api.router.lifespan_context = lifespan\napp = api\n",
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
    "a factory that returns a top-level function's app": _GOOD_LIFESPAN
    + "def build():\n    return FastAPI(lifespan=lifespan)\n\n"
    + "def create_app():\n    return build()\n\napp = create_app()\n",
    "a factory that returns a call of itself": _GOOD_LIFESPAN
    + "def create_app():\n    return create_app()\n\napp = create_app()\n",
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
    "a wrapper that calls it without entering it": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    lifespan(app)\n    yield\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    "a wrapper that stores it unentered": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    app.state.cm = lifespan(app)\n"
    + "    yield\n\napp = FastAPI(lifespan=outer)\n",
    "a wrapper that awaits it": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    await lifespan(app)\n    yield\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    # An enter_async_context(...) call that is not awaited where it is made never enters
    # the holder (the app starts with only a "never awaited" warning).
    "a wrapper whose exit stack enters it unawaited": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n"
    + "    async with AsyncExitStack() as stack:\n"
    + "        stack.enter_async_context(lifespan(app))\n        yield\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    "a wrapper that hands its exit stack's entering to a task": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n"
    + "    async with AsyncExitStack() as stack:\n"
    + "        asyncio.create_task(stack.enter_async_context(lifespan(app)))\n"
    + "        yield\n\napp = FastAPI(lifespan=outer)\n",
    "a wrapper that enters it in a nested function": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    async def later():\n"
    + "        async with lifespan(app):\n            pass\n    yield\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    "a wrapper that enters it after its own yield": _GOOD_LIFESPAN
    + "@asynccontextmanager\nasync def outer(app):\n    yield\n"
    + "    async with lifespan(app):\n        pass\n\napp = FastAPI(lifespan=outer)\n",
    "a plain def that returns another": _GOOD_LIFESPAN
    + _OTHER
    + "def outer(app):\n    lifespan(app)\n    return other(app)\n\n"
    + "app = FastAPI(lifespan=outer)\n",
    "the lifespan name rebound": _GOOD_LIFESPAN
    + _OTHER
    + "lifespan = other\napp = FastAPI(lifespan=lifespan)\n",
    "a later def of the same name": _GOOD_MAIN + "async def lifespan(app):\n    yield\n",
    "the holder rebound by a later import": _GOOD_LIFESPAN
    + "from herd_common.lifespans import lifespan\napp = FastAPI(lifespan=lifespan)\n",
    "the holder rebound in a block": _GOOD_LIFESPAN
    + _OTHER
    + "if DEBUG:\n    lifespan = other\napp = FastAPI(lifespan=lifespan)\n",
    "the holder rebound by a class": _GOOD_LIFESPAN
    + "class lifespan:\n    pass\n\napp = FastAPI(lifespan=lifespan)\n",
    "the holder redefined in a block": _GOOD_LIFESPAN
    + "if DEBUG:\n    async def lifespan(app):\n        yield\n\n"
    + "app = FastAPI(lifespan=lifespan)\n",
    "the call in a nested function": (
        "async def lifespan(app):\n    async def inner():\n"
        f"        await {_CALL}\n    yield\n\n"
        "app = FastAPI(lifespan=lifespan)\n"
    ),
}

# Honest reshapings: each must pass.
_BOUND = {
    "as written": _GOOD_MAIN,
    "an annotated binding": _GOOD_LIFESPAN + "app: FastAPI = FastAPI(lifespan=lifespan)\n",
    "through the module": _GOOD_LIFESPAN + "app = fastapi.FastAPI(lifespan=lifespan)\n",
    "keyword unpacking beside an explicit lifespan": _GOOD_LIFESPAN
    + "extra = {'docs_url': None}\napp = FastAPI(**extra, lifespan=lifespan)\n",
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
    "a wrapper entering two at once": _GOOD_LIFESPAN
    + _OTHER
    + "@asynccontextmanager\nasync def combined(app):\n"
    + "    async with lifespan(app), other(app):\n        yield\n\n"
    + "app = FastAPI(lifespan=combined)\n",
    "a wrapper with an exit stack": _GOOD_LIFESPAN
    + _OTHER
    + "@asynccontextmanager\nasync def combined(app):\n"
    + "    async with AsyncExitStack() as stack:\n"
    + "        await stack.enter_async_context(lifespan(app))\n"
    + "        await stack.enter_async_context(other(app))\n        yield\n\n"
    + "app = FastAPI(lifespan=combined)\n",
    "a plain def that returns it": _GOOD_LIFESPAN
    + "def lifespan_factory(app):\n    return lifespan(app)\n\n"
    + "app = FastAPI(lifespan=lifespan_factory)\n",
    "a factory using a nesting wrapper": _GOOD_LIFESPAN
    + _OTHER
    + "@asynccontextmanager\nasync def both(app):\n    async with lifespan(app):\n"
    + "        async with other(app):\n            yield\n\n"
    + "def create_app():\n    return FastAPI(lifespan=both)\n\napp = create_app()\n",
    "an exit stack entering a plain def": _GOOD_LIFESPAN
    + "def _ls(app):\n    return lifespan(app)\n\n"
    + "@asynccontextmanager\nasync def combined(app):\n"
    + "    async with AsyncExitStack() as stack:\n"
    + "        await stack.enter_async_context(_ls(app))\n        yield\n\n"
    + "app = FastAPI(lifespan=combined)\n",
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
    "a star import before everything it could rebind": "from app.models import *\n" + _GOOD_MAIN,
    "a star import before a name is bound again": "api = FastAPI()\nfrom app.models import *\n"
    + _GOOD_LIFESPAN
    + "api = FastAPI(lifespan=lifespan)\napp = api\n",
    "a comprehension whose variable is named app": _GOOD_MAIN
    + "titles = [app.title for app in (app,)]\nnames = {app: 1 for app in ()}\n",
    "the holder with a try around the yield": (
        "@asynccontextmanager\nasync def lifespan(app):\n"
        f"    try:\n        await {_CALL}\n        yield\n    finally:\n"
        "        await engine.dispose()\n\napp = FastAPI(lifespan=lifespan)\n"
    ),
}


# What each shape above is reported for (a fragment of one of its problems), so no shape
# passes the table for a reason other than its own.
_NO_LIFESPAN = "the served app gets no lifespan, so lifespan"
_NEVER_ENTERS = "which never enters lifespan, the function that calls"
_NOT_A_FUNCTION = "not a function app/main.py defines at its top level"
_NOT_FOLLOWED_HERE = "where this guard does not follow it"
_NOT_FASTAPI = "which this guard does not follow (it reads FastAPI(...), a name bound"
_IN_A_BLOCK = "inside a block or as a target, which this guard does not follow"
_NOT_BOUND_HOLDER = "which is not a function the top level of app/main.py binds"
_STAR = "and it can bind any name, which this guard does not follow"
_RETURNS_IN_A_BLOCK = "create_app returns inside a block, which this guard does not follow"
_AFTER_THE_LAST_STAR = "after the last star import, or extend the guard"
_WHY = {
    "no lifespan argument": _NO_LIFESPAN,
    "lifespan=None": _NO_LIFESPAN,
    "a different function": _NEVER_ENTERS,
    "an imported lifespan": _NOT_A_FUNCTION,
    "a lambda": _NOT_A_FUNCTION,
    "keyword unpacking": "passes ** to FastAPI(...) with no lifespan=",
    "keyword unpacking beside other keywords": "passes ** to FastAPI(...) with no lifespan=",
    "overwritten on the router": _NEVER_ENTERS,
    "overwritten with None": _NO_LIFESPAN,
    "router set before the app is built": _NOT_FOLLOWED_HERE,
    "overwritten inside a function": _NOT_FOLLOWED_HERE,
    "overwritten through an alias of the router": _NOT_FOLLOWED_HERE,
    "overwritten in a block": _NOT_FOLLOWED_HERE,
    "only on an included router": "reaches it only through include_router",
    "a factory that drops it": _NO_LIFESPAN,
    "a factory whose local app drops it": _NO_LIFESPAN,
    "a factory that overwrites it": _NEVER_ENTERS,
    "a factory with a branch": _RETURNS_IN_A_BLOCK,
    "a factory whose every branch passes it": _RETURNS_IN_A_BLOCK,
    "a factory with a second return that drops it": _NO_LIFESPAN,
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
    "the served app rebound by := in a comprehension": _IN_A_BLOCK,
    "the served app rebound by := in a decorator": _IN_A_BLOCK,
    "the served app rebound by := in a nested function's annotation": _IN_A_BLOCK,
    "the served app rebound by a class": "app is bound to class app:, " + _NOT_FASTAPI,
    "the served app rebound by an import in a block": _IN_A_BLOCK,
    "the package imported in a block": _IN_A_BLOCK,
    "the package imported in a try": _IN_A_BLOCK,
    "the served app rebound by a def in a block": _IN_A_BLOCK,
    "the served app rebound by a class in a block": _IN_A_BLOCK,
    "the served app rebound as an except target": _IN_A_BLOCK,
    "the served app rebound by a match capture": _IN_A_BLOCK,
    "the served app rebound by a match star": _IN_A_BLOCK,
    "the served app rebound by a match mapping rest": _IN_A_BLOCK,
    "a star import at the end": "define lifespan " + _AFTER_THE_LAST_STAR,
    "a star import after the wrapper's def": "define outer " + _AFTER_THE_LAST_STAR,
    "a star import in a block": "inside a block, " + _STAR,
    "a star import before the router is set": "after app is bound, " + _STAR,
    "a star import after an alias is bound": "after api is bound, " + _STAR,
    "an alias rebound in a block before it is used": "binds api inside a block",
    "set on an alias of the app": _NOT_FOLLOWED_HERE,
    "a factory whose local app is rebound in a block": "binds application inside a block",
    "a factory that returns another call": "a call of create_app, which returns build(), ",
    "a factory that returns a top-level function's app": "create_app, which returns build(), ",
    "a factory that returns a call of itself": "create_app, which returns create_app(), ",
    "a factory with a bare return": "create_app, which builds app, returns None",
    "the served app rebound from a function": "rebinds app from a function (global)",
    "the served app built only in a block": "binds no top-level app",
    "no served app": "binds no top-level app",
    "a served app of another class": _NOT_FASTAPI,
    "a wrapper that only names it": "the served app's lifespan is outer, " + _NEVER_ENTERS,
    "a wrapper that calls it without entering it": _NEVER_ENTERS,
    "a wrapper that stores it unentered": _NEVER_ENTERS,
    "a wrapper that awaits it": _NEVER_ENTERS,
    "a wrapper whose exit stack enters it unawaited": _NEVER_ENTERS,
    "a wrapper that hands its exit stack's entering to a task": _NEVER_ENTERS,
    "a wrapper that enters it in a nested function": _NEVER_ENTERS,
    "a wrapper that enters it after its own yield": _NEVER_ENTERS,
    "a plain def that returns another": _NEVER_ENTERS,
    "the lifespan name rebound": _NOT_BOUND_HOLDER,
    "a later def of the same name": _NOT_BOUND_HOLDER,
    "the holder rebound by a later import": _NOT_BOUND_HOLDER,
    "the holder rebound in a block": _NOT_BOUND_HOLDER,
    "the holder rebound by a class": _NOT_BOUND_HOLDER,
    "the holder redefined in a block": _NOT_BOUND_HOLDER,
    "the call in a nested function": "called in inner, " + _NOT_BOUND_HOLDER,
}

_WHAT_TO_DO = "; build the app as `app = FastAPI(..., lifespan=lifespan)` or extend the guard"


def test_main_detector_reports_a_served_app_that_does_not_run_the_lifespan_with_the_call():
    assert _WHY.keys() == _UNBOUND.keys()
    for label, source in _UNBOUND.items():
        problems = main_problems("acl", source)
        assert any(_WHY[label] in problem for problem in problems), (label, problems)
        assert all(problem.startswith("service acl: ") for problem in problems), label


def test_main_detector_accepts_honest_reshapings_of_the_lifespan_binding():
    for label, source in _BOUND.items():
        assert main_problems("acl", source) == [], label


def test_main_detector_ends_each_message_on_a_shape_it_does_not_follow_with_what_to_do():
    # A message on what the guard found the app does not do says so plainly; every other
    # one is about a shape it does not read, and says what to do: for a function a star
    # import after its def unbinds, to define it after the last star import.
    found = (_NO_LIFESPAN, "has no return", "returns None", "binds no top-level", _NOT_BOUND_HOLDER)
    unread = starred = 0
    for label, source in _UNBOUND.items():
        for problem in main_problems("acl", source):
            if "star import, or extend the guard" in problem:
                assert re.search(
                    r"; define (\w+) after the last star import, or extend the "
                    r"guard$",
                    problem,
                ), (label, problem)
                assert " runs `from app.patches import *` after the def of " in problem
                starred += 1
            elif any(fragment in problem for fragment in found):
                assert "extend the guard" not in problem, (label, problem)
            else:
                assert problem.endswith(_WHAT_TO_DO), (label, problem)
                unread += 1
    assert unread >= 50 and starred == 2
    renamed = _GOOD_MAIN.replace("def lifespan", "def start_and_stop").replace(
        "lifespan=lifespan", "**extra"
    )
    [problem] = main_problems("acl", renamed)
    assert problem.endswith("lifespan=start_and_stop)` or extend the guard")


def test_main_detector_says_which_app_lacks_the_lifespan_and_which_function_never_runs():
    assert main_problems("acl", _UNBOUND["no lifespan argument"]) == [
        "service acl: the served app gets no lifespan, so lifespan, which calls "
        "create_all_and_stamp, never runs"
    ]
    assert main_problems("acl", _UNBOUND["a different function"]) == [
        "service acl: the served app's lifespan is other, which never enters lifespan, the "
        "function that calls create_all_and_stamp (as an `async with` item, the argument "
        "of an awaited enter_async_context(...), or a return value, before a yield)" + _WHAT_TO_DO
    ]
    # A star import after the def of the holder, or of the function given as the
    # lifespan, unbinds it: the message names that line and says what to do.
    assert main_problems("acl", _UNBOUND["a star import at the end"]) == [
        "service acl: create_all_and_stamp is called in lifespan, which is not a function "
        "the top level of app/main.py binds that name to: app/main.py line 11 runs `from "
        "app.patches import *` after the def of lifespan, and it can bind any name; define "
        "lifespan after the last star import, or extend the guard"
    ]
    assert main_problems("acl", _UNBOUND["a star import after the wrapper's def"]) == [
        "service acl: the served app's lifespan is outer, which is not a function the top "
        "level of app/main.py binds that name to: app/main.py line 6 runs `from "
        "app.patches import *` after the def of outer, and it can bind any name; define "
        "outer after the last star import, or extend the guard"
    ]
    # Rebound by anything else, after a star import or not, the holder's message names no
    # star import.
    for after in ("", "from app.patches import *\n"):
        rebound = _GOOD_LIFESPAN + after + "lifespan = other\napp = FastAPI(lifespan=lifespan)\n"
        assert main_problems("acl", rebound) == [
            "service acl: create_all_and_stamp is called in lifespan, which is not a function "
            "the top level of app/main.py binds that name to"
        ], after
    assert main_problems("acl", _UNBOUND["an imported lifespan"]) == [
        "service acl: the served app's lifespan is internal_client_lifespan, not a function "
        "app/main.py defines at its top level" + _WHAT_TO_DO
    ]
    [problem] = main_problems("acl", _UNBOUND["overwritten inside a function"])
    assert problem.startswith("service acl: app/main.py line ")
    assert problem.endswith(
        "sets app.router.lifespan_context where this guard does not follow it" + _WHAT_TO_DO
    )
    for before in ("", "from app.models import *\n"):
        # A star import before any binding of app says nothing about one after it.
        assert main_problems("acl", before + _UNBOUND["no served app"]) == [
            "service acl: app/main.py binds no top-level app, the object "
            "`uvicorn app.main:app` serves"
        ], before
    # FastAPI passes an included router's lifespan on to the app; the guard does not
    # follow include_router, and says so rather than that the holder never runs.
    assert main_problems("acl", _UNBOUND["only on an included router"]) == [
        "service acl: the served app gets no lifespan of its own; the lifespan given to "
        "APIRouter(...) on line 9 reaches it only through include_router, which this "
        "guard does not follow" + _WHAT_TO_DO
    ]
    assert main_problems("acl", _UNBOUND["a factory that returns a top-level function's app"]) == [
        "service acl: app is bound to a call of create_app, which returns build(), which "
        "this guard does not follow (it reads a return of FastAPI(...) or of a name bound "
        "to one before that return)" + _WHAT_TO_DO
    ]
    assert main_problems("acl", _UNBOUND["a factory whose every branch passes it"]) == [
        "service acl: app/main.py line 11: create_app returns inside a block, which this "
        "guard does not follow" + _WHAT_TO_DO
    ]
    assert main_problems("acl", _UNBOUND["a star import before the router is set"]) == [
        "service acl: app/main.py line 2 runs `from app.patches import *` after app is "
        "bound, and it can bind any name, which this guard does not follow" + _WHAT_TO_DO
    ]
    assert main_problems("acl", _UNBOUND["the package imported in a block"]) == [
        "service acl: app/main.py line 12 binds app inside a block or as a target, which "
        "this guard does not follow" + _WHAT_TO_DO
    ]


def _drop_lifespan_keyword(tree: ast.Module) -> int:
    dropped = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "FastAPI":
            kept = [k for k in node.keywords if k.arg != "lifespan"]
            dropped += len(node.keywords) - len(kept)
            node.keywords = kept
    return dropped


def _is_the_schema_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", None) == "create_all_and_stamp"


def _null_the_schema(tree: ast.Module) -> int:
    nulled = 0
    for node in ast.walk(tree):
        if _is_the_schema_call(node):
            for keyword in node.keywords:
                if keyword.arg == "schema":
                    keyword.value = ast.Constant(None)
                    nulled += 1
    return nulled


def _unawait_the_call(tree: ast.Module) -> int:
    unawaited = 0
    for node in ast.walk(tree):
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.Await) and _is_the_schema_call(value.value):
                setattr(node, field, value.value)
                unawaited += 1
    return unawaited


def _yield_before_the_call(tree: ast.Module) -> int:
    holders = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and any(_is_the_schema_call(inner) for inner in _walk_scope(node.body))
    ]
    for holder in holders:
        holder.body.insert(0, ast.Expr(ast.Yield(None)))
    return len(holders)


@pytest.mark.parametrize("name", sorted(compose_schema_services(_base_services())))
def test_each_real_service_is_reported_with_its_schema_step_unbound_dropped_unawaited_or_late(
    name,
):
    # The real app/main.py of every schema-owning service, changed in memory the ways
    # no unit suite on SQLite can see. Nothing here runs a service's own start-up test;
    # the guard alone must report the change, naming the service.
    source = (SERVICES_DIR / name / "app" / "main.py").read_text()
    assert main_problems(name, source) == []
    for mutate, expected in (
        (_drop_lifespan_keyword, "the served app gets no lifespan"),
        (_null_the_schema, "the call passes schema=None"),
        (_unawait_the_call, "the call of create_all_and_stamp is not awaited"),
        (_yield_before_the_call, "create_all_and_stamp is called after a yield of"),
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
