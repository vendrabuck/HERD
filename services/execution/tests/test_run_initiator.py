"""Every execution run records what started it (issue #1937, CFG-RUN-10, CFG-RUN-2,
CFG-RUN-5).

The invariant: every row of `execution_runs` names its initiator, one `RunInitiator`
value, written by `create_execution_run` in the same INSERT as the row, and no writer
can be added without choosing one.

- The writers, enumerated: an AST scan of every `.py` file under
  `services/execution/app` lists every call of `create_execution_run` and
  `run_driver_action`, by its own name (`f(...)`) or as an attribute
  (`module.f(...)`), with the function it is in and the source text of the
  `initiator` keyword it passes (`<missing>` for none, so a value passed through
  `**kwargs` shows as missing), and compares the list with `WRITERS` written out here,
  so a new call site, a moved one, or a changed value fails until the table names it.
  It fails on every other reference to either function: an import under another name
  (`import ... as`), the name used without being called (assigned, passed as an
  argument, wrapped in `functools.partial`), and a call outside any function. It
  lists every call of `ExecutionRun`, by name or as an attribute, and requires the
  only one to be in `create_execution_run`; and it fails on every reference to
  `ExecutionRun` outside its model module but those forms: an import under its own
  name, a type annotation, a column read (`ExecutionRun.<column>`), and the first
  argument of `select`, `update`, or a `get` (a session's), so a Core insert
  (`insert(ExecutionRun)`, `ExecutionRun.__table__.insert()`), an alias, or the class
  passed anywhere else fails. It also requires that every call naming one of the nil
  system users directly passes that user's initiator, and that the recipe step, which
  hard-codes `dynamic_instance`, takes no initiator of its own. Its limits: it sees
  names, not values, so a call reached through `getattr`, a string, or a callable
  read from a container is not seen, nor a nil user held in a variable; it reads only
  `services/execution/app`, so the migrations, the tests, `scripts/`, other services,
  and SQL text that writes `execution_runs` are not scanned; and the model module
  (`app/models/execution_run.py`) is not read for references at all. It looks at who
  creates a run, not at later changes: an `update(...)` of the column or an assignment
  to a fetched row's `initiator` is not reported.
- The keyword is required: both functions take `initiator` keyword-only with no
  default, so a call without it is a TypeError before anything is written; a value
  outside the set, and `unknown`, raise ValueError before anything is written;
  `retried_by` goes with `retry` and nothing else.
- The column: NOT NULL with no default and a CHECK over the nine values, so a row
  written around the function without a value, or with another one, is refused.
- The routes (functional, through the real app and a real JWT): the device check
  writes `device_check` on its three runs; an execute writes `user` for a login
  token and for any token whose `auth_source` is not exactly `api_token`, and
  `api_token` for one whose is; the internal execute writes `scheduled_apply`; a retry
  writes `retry`, keeps the original's user, and records the retrying admin in
  `retried_by`. Every answer carries `initiator` and `retried_by`.
- The list: `initiator` and `exclude_initiator`, alone and with every other filter,
  agree with the same filter computed here over the seeded rows, `total` with the
  pages; a value outside the set is 422; a non-admin's list is narrowed, never
  widened.

The health poll's, the wiring layers', and the recipe step's own rows are pinned where
their audits already read every run they write (`test_health_poll_audit.py`,
`test_nats_consumer_wiring_changed.py`, `test_nats_consumer_l2_reconcile.py`,
`test_nats_consumer_l3_reconcile.py`, `test_nats_consumer_vlan_definitions.py`,
`test_recipe_step_audit.py`).
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import itertools
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun, RunInitiator
from app.routers import executions as ex_router
from app.routers.executions import get_current_user_payload
from app.schemas.execution import ExecutionRunResponse
from app.services import device_visibility
from app.services import execution_service as ex_service
from app.services.execution_service import create_execution_run, run_driver_action
from app.services.nats_consumer import _run_recipe_step
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

APP_DIR = Path(__file__).resolve().parent.parent / "app"

# The nine values, written out rather than read from the enum, so a value added to or
# dropped from `RunInitiator` fails here until the spec rule and the migration agree.
ALL_VALUES = (
    "user",
    "api_token",
    "scheduled_apply",
    "retry",
    "health_poll",
    "device_check",
    "wiring",
    "dynamic_instance",
    "unknown",
)
# The values a writer may name: every one but `unknown`.
WRITTEN_VALUES = ALL_VALUES[:-1]

# Every call that writes a run, by (file under app/, enclosing function), each call's
# `initiator` argument as source text, in source order.
WRITERS: dict[tuple[str, str], list[str]] = {
    ("routers/executions.py", "device_check"): ["RunInitiator.DEVICE_CHECK"] * 3,
    ("routers/executions.py", "manual_execute"): ["execute_initiator(payload)"],
    ("routers/executions.py", "internal_execute"): ["RunInitiator.SCHEDULED_APPLY"],
    ("routers/executions.py", "retry_run"): ["RunInitiator.RETRY"],
    ("services/execution_service.py", "run_driver_action"): ["initiator"],
    ("services/health_scheduler.py", "fire_poll"): ["RunInitiator.HEALTH_POLL"] * 3,
    ("services/nats_consumer.py", "_run_recipe_step"): ["RunInitiator.DYNAMIC_INSTANCE"],
    ("services/nats_consumer.py", "_apply_wiring_pairs"): ["RunInitiator.WIRING"] * 2,
    ("services/nats_consumer.py", "_apply_one_port_action"): ["RunInitiator.WIRING"],
    ("services/nats_consumer.py", "_run_vlan_definition_op"): ["RunInitiator.WIRING"],
    ("services/nats_consumer.py", "_apply_l2_memberships"): ["RunInitiator.WIRING"] * 2,
    ("services/nats_consumer.py", "_undo_lost_join"): ["RunInitiator.WIRING"],
    ("services/nats_consumer.py", "_apply_one_vlan_action"): ["RunInitiator.WIRING"],
    ("services/nats_consumer.py", "_drive_l3_route"): ["RunInitiator.WIRING"],
    ("services/nats_consumer.py", "_apply_l3_adjacency"): ["RunInitiator.WIRING"] * 2,
}
# The three dynamic-instance paths, each calling the recipe step for login, the
# instance method, and logout.
RECIPE_CALLERS = {
    "_destroy_orphaned_instance": 3,
    "_provision_one_instance": 3,
    "_teardown_attempt": 3,
}
# The nil-UUID users and the one initiator each may be written with.
SYSTEM_USERS = {
    "WIRING_SYSTEM_USER": "RunInitiator.WIRING",
    "SYSTEM_POLL_USER_ID": "RunInitiator.HEALTH_POLL",
}


WRITER_FUNCTIONS = ("create_execution_run", "run_driver_action")
MODEL_MODULE = "models/execution_run.py"
THE_BUILDER = "services/execution_service.py:create_execution_run"
# The calls that may take the model class itself as their first argument: a query
# (`select`, `update`) and a session's `get`; none of them builds a row.
MODEL_ARGUMENT_CALLS = {"select", "update", "get"}
COLUMNS = frozenset(ExecutionRun.__table__.columns.keys())
FIX_HINT = (
    "call it by its own name (or as `module.name`) inside a function, with "
    "initiator= at the call, so the scan lists the call"
)


class Scan(NamedTuple):
    writers: dict[tuple[str, str], list[str]]
    recipe_callers: dict[str, int]
    builders: list[str]
    system_user_problems: list[str]
    reference_problems: list[str]


def _functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _called_name(call: ast.Call) -> str | None:
    """The name a call calls: `f(...)` and `anything.f(...)` both call `f`."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _calls_in(fn: ast.AST, name: str):
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and _called_name(node) == name and node is not fn:
            yield node


def _referenced_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _annotation_nodes(tree: ast.AST) -> set[int]:
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            roots += [a.annotation for a in every if a is not None and a.annotation]
            if node.returns is not None:
                roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
    return {id(n) for root in roots for n in ast.walk(root)}


def _references(tree: ast.AST, rel: str) -> tuple[list[str], list[str]]:
    """Every reference to the two writer functions and to `ExecutionRun` in a module.

    Returns the `ExecutionRun` builders (`<file>:<function>`) and the problems: any
    reference that is not one of the forms listed in the module docstring.
    """
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    annotations = _annotation_nodes(tree)
    builders: list[str] = []
    problems: list[str] = []

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        while (node := parents.get(id(node))) is not None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                watched = (*WRITER_FUNCTIONS, "ExecutionRun")
                if alias.name in watched and alias.asname not in (None, alias.name):
                    problems.append(
                        f"{rel}:{node.lineno} imports {alias.name} as {alias.asname}: "
                        "import it under its own name"
                    )
            continue
        name = _referenced_name(node)
        if name is None or not isinstance(node, (ast.Name, ast.Attribute)):
            continue
        parent = parents.get(id(node))
        is_called = isinstance(parent, ast.Call) and parent.func is node
        if name in WRITER_FUNCTIONS:
            if not is_called:
                problems.append(
                    f"{rel}:{node.lineno} refers to {name} without calling it: {FIX_HINT}"
                )
            elif enclosing_function(node) is None:
                problems.append(f"{rel}:{node.lineno} calls {name} outside a function: {FIX_HINT}")
        elif name == "ExecutionRun" and rel != MODEL_MODULE:
            if is_called:
                fn = enclosing_function(node)
                builders.append(f"{rel}:{fn.name if fn is not None else '<module>'}")
            elif id(node) in annotations:
                continue
            elif (
                isinstance(parent, ast.Attribute)
                and parent.value is node
                and parent.attr in COLUMNS
            ):
                continue
            elif (
                isinstance(parent, ast.Call)
                and parent.args[:1] == [node]
                and _called_name(parent) in MODEL_ARGUMENT_CALLS
            ):
                continue
            else:
                problems.append(
                    f"{rel}:{node.lineno} refers to ExecutionRun in a form the scan does not "
                    "know: a run row is built only by create_execution_run; read the model "
                    "through a column, an annotation, select(), update(), or a session's get()"
                )
    return builders, problems


def _scan(app_dir: Path = APP_DIR) -> Scan:
    writers: dict[tuple[str, str], list[str]] = {}
    recipe_callers: dict[str, int] = {}
    builders: list[str] = []
    system_user_problems: list[str] = []
    reference_problems: list[str] = []
    for path in sorted(app_dir.rglob("*.py")):
        rel = path.relative_to(app_dir).as_posix()
        tree = ast.parse(path.read_text())
        for fn in _functions(tree):
            # Only calls directly inside this function, not in a nested one.
            nested = {id(n) for inner in _functions(fn) if inner is not fn for n in ast.walk(inner)}
            for name in WRITER_FUNCTIONS:
                for call in _calls_in(fn, name):
                    if id(call) in nested:
                        continue
                    initiator = next((k.value for k in call.keywords if k.arg == "initiator"), None)
                    text = ast.unparse(initiator) if initiator is not None else "<missing>"
                    writers.setdefault((rel, fn.name), []).append((call.lineno, text))
                    names = {n.id for n in ast.walk(call) if isinstance(n, ast.Name)}
                    for user, expected in SYSTEM_USERS.items():
                        if user in names and text != expected:
                            system_user_problems.append(f"{rel}:{call.lineno} {user} with {text}")
            for call in _calls_in(fn, "_run_recipe_step"):
                if id(call) not in nested:
                    recipe_callers[fn.name] = recipe_callers.get(fn.name, 0) + 1
        found_builders, problems = _references(tree, rel)
        builders += found_builders
        reference_problems += problems
    ordered = {key: [text for _line, text in sorted(calls)] for key, calls in writers.items()}
    return Scan(ordered, recipe_callers, builders, system_user_problems, reference_problems)


def test_every_run_writer_names_its_initiator():
    scan = _scan()
    assert scan.reference_problems == []
    assert scan.writers == WRITERS
    assert scan.recipe_callers == RECIPE_CALLERS
    assert scan.builders == [THE_BUILDER]
    assert scan.system_user_problems == []
    assert "initiator" not in inspect.signature(_run_recipe_step).parameters


def _scan_of(tmp_path: Path, files: dict[str, str]) -> Scan:
    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    return _scan(tmp_path)


def test_the_scan_sees_a_writer_without_an_initiator(tmp_path):
    """The scan's own check in both directions: a call that names no initiator is
    reported as `<missing>`, and a wiring call naming another initiator is a problem."""
    scan = _scan_of(
        tmp_path,
        {
            "services/x.py": (
                "async def f():\n"
                "    await create_execution_run(db, initiator=RunInitiator.WIRING)\n"
                "    await run_driver_action(db)\n"
                "async def g():\n"
                "    await create_execution_run(\n"
                "        db, WIRING_SYSTEM_USER, initiator=RunInitiator.USER\n"
                "    )\n"
            )
        },
    )
    assert scan.writers == {
        ("services/x.py", "f"): ["RunInitiator.WIRING", "<missing>"],
        ("services/x.py", "g"): ["RunInitiator.USER"],
    }
    assert scan.system_user_problems == [
        "services/x.py:5 WIRING_SYSTEM_USER with RunInitiator.USER"
    ]
    assert scan.reference_problems == []


# Every form the app uses today, each in the shape it has there; the scan lists the
# calls and the one builder and reports no problem.
HONEST = {
    "models/execution_run.py": (
        "class ExecutionRun(Base):\n    __tablename__ = 'execution_runs'\nX = ExecutionRun\n"
    ),
    "models/__init__.py": (
        "from app.models.execution_run import ExecutionRun\n__all__ = ['ExecutionRun']\n"
    ),
    "services/execution_service.py": (
        "from app.models.execution_run import ExecutionRun, RunInitiator\n"
        "async def create_execution_run(db, *, initiator) -> ExecutionRun:\n"
        "    run = ExecutionRun(initiator=initiator.value)\n"
        "    return run\n"
        "async def get_execution_run(db, run_id) -> ExecutionRun | None:\n"
        "    return await db.get(ExecutionRun, run_id)\n"
        "async def list_runs(db) -> tuple[list[ExecutionRun], int]:\n"
        "    query = select(ExecutionRun).where(ExecutionRun.device_id.in_(ids))\n"
        "    query = query.where(ExecutionRun.port_a.is_(None))\n"
        "    query = query.order_by(ExecutionRun.created_at.desc(), ExecutionRun.id)\n"
        "    found = select(ExecutionRun.id).where(ExecutionRun.status == 'SUCCESS')\n"
        "    await db.execute(update(ExecutionRun).where(ExecutionRun.id == run_id))\n"
        "    await db.get(ExecutionRun, run_id, populate_existing=True)\n"
        "    return storable_driver_value(error, ExecutionRun.error)\n"
        "async def run_driver_action(db, *, initiator, retried_by=None):\n"
        "    run: ExecutionRun = await create_execution_run(db, initiator=initiator)\n"
        "    return run\n"
    ),
    "routers/executions.py": (
        "from app.models.execution_run import ExecutionRun, RunInitiator\n"
        "from app.services.execution_service import (\n"
        "    fetch_device,\n"
        "    run_driver_action,\n"
        ")\n"
        "async def recover(run: ExecutionRun) -> dict:\n"
        "    return {}\n"
        "async def manual_execute():\n"
        "    return await run_driver_action(db, initiator=RunInitiator.USER)\n"
    ),
    "services/nats_consumer.py": (
        "async def _run_recipe_step(db):\n"
        "    from app.services.execution_service import (\n"
        "        create_execution_run,\n"
        "        update_execution_run,\n"
        "    )\n"
        "    return await create_execution_run(db, initiator=RunInitiator.DYNAMIC_INSTANCE)\n"
        "async def via_module():\n"
        "    from app.services import execution_service\n"
        "    return await execution_service.run_driver_action(db, initiator=RunInitiator.WIRING)\n"
    ),
}


def test_the_scan_takes_every_form_the_app_uses(tmp_path):
    scan = _scan_of(tmp_path, HONEST)
    assert scan.reference_problems == []
    assert scan.builders == [THE_BUILDER]
    assert scan.writers == {
        ("services/execution_service.py", "run_driver_action"): ["initiator"],
        ("routers/executions.py", "manual_execute"): ["RunInitiator.USER"],
        ("services/nats_consumer.py", "_run_recipe_step"): ["RunInitiator.DYNAMIC_INSTANCE"],
        ("services/nats_consumer.py", "via_module"): ["RunInitiator.WIRING"],
    }


BYPASSES = {
    "attribute-call": (
        "from app.services import execution_service\n"
        "async def poll():\n"
        "    await execution_service.run_driver_action(db, WIRING_SYSTEM_USER, "
        "initiator=RunInitiator.USER)\n",
        "writers",
    ),
    "alias": (
        "from app.services.execution_service import run_driver_action as rda\n"
        "async def poll():\n"
        "    await rda(db, SYSTEM_POLL_USER_ID, initiator=RunInitiator.USER)\n",
        "services/probe.py:1 imports run_driver_action as rda: import it under its own name",
    ),
    "partial": (
        "import functools\n"
        "async def poll():\n"
        "    w = functools.partial(run_driver_action, initiator=RunInitiator.USER)\n"
        "    await w(db, WIRING_SYSTEM_USER)\n",
        f"services/probe.py:3 refers to run_driver_action without calling it: {FIX_HINT}",
    ),
    "assigned": (
        "async def poll():\n"
        "    writer = create_execution_run\n"
        "    await writer(db, initiator=RunInitiator.USER)\n",
        f"services/probe.py:2 refers to create_execution_run without calling it: {FIX_HINT}",
    ),
    "module-level-call": (
        "RUN = create_execution_run(db, initiator=RunInitiator.USER)\n",
        f"services/probe.py:1 calls create_execution_run outside a function: {FIX_HINT}",
    ),
    "builder-through-attribute": (
        "from app.models import execution_run\n"
        "async def poll():\n"
        "    db.add(execution_run.ExecutionRun(initiator='user'))\n",
        "builders",
    ),
    "builder-alias": (
        "from app.models.execution_run import ExecutionRun as Run\n"
        "async def poll():\n"
        "    db.add(Run(initiator='user'))\n",
        "services/probe.py:1 imports ExecutionRun as Run: import it under its own name",
    ),
    "builder-passed": (
        "import functools\n"
        "async def poll():\n"
        "    db.add(functools.partial(ExecutionRun, initiator='user')())\n",
        "services/probe.py:3 refers to ExecutionRun in a form the scan does not know: a run "
        "row is built only by create_execution_run; read the model through a column, an "
        "annotation, select(), update(), or a session's get()",
    ),
    "builder-core-insert": (
        "async def poll():\n    await db.execute(insert(ExecutionRun).values(initiator='user'))\n",
        "services/probe.py:2 refers to ExecutionRun in a form the scan does not know: a run "
        "row is built only by create_execution_run; read the model through a column, an "
        "annotation, select(), update(), or a session's get()",
    ),
    "table-insert": (
        "async def poll():\n"
        "    await db.execute(ExecutionRun.__table__.insert().values(initiator='user'))\n",
        "services/probe.py:2 refers to ExecutionRun in a form the scan does not know: a run "
        "row is built only by create_execution_run; read the model through a column, an "
        "annotation, select(), update(), or a session's get()",
    ),
}


@pytest.mark.parametrize("bypass", BYPASSES, ids=list(BYPASSES))
def test_the_scan_fails_on_each_way_around_it(tmp_path, bypass):
    """Each form that once passed the scan unseen, or would write a row around
    `create_execution_run`, now fails it: an attribute call is listed (so the table
    no longer matches), a builder through an attribute is a second builder, and every
    other form is a reference problem whose message says what to do."""
    source, outcome = BYPASSES[bypass]
    scan = _scan_of(tmp_path, {**HONEST, "services/probe.py": source})
    if outcome == "writers":
        assert scan.writers[("services/probe.py", "poll")] == ["RunInitiator.USER"]
        assert scan.system_user_problems == [
            "services/probe.py:3 WIRING_SYSTEM_USER with RunInitiator.USER"
        ]
        assert scan.reference_problems == []
    elif outcome == "builders":
        assert scan.builders == [THE_BUILDER, "services/probe.py:poll"]
        assert scan.reference_problems == []
    else:
        assert scan.reference_problems == [outcome]


def test_the_enum_holds_exactly_the_nine_values():
    assert tuple(v.value for v in RunInitiator) == ALL_VALUES


def test_the_migration_writes_the_values_of_the_model():
    """Migration 0027 freezes the model's values in the model's order, so the CHECK it
    builds is the one `create_all` builds (the parity suite compares the two)."""
    path = APP_DIR.parent / "migrations" / "versions" / "0027_execution_run_initiator.py"
    spec = importlib.util.spec_from_file_location("execution_run_initiator_0027", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.INITIATORS == ALL_VALUES
    assert (migration.revision, migration.down_revision) == ("0027", "0026")


@pytest.mark.parametrize("function", [create_execution_run, run_driver_action])
def test_initiator_is_a_required_keyword_with_no_default(function):
    parameter = inspect.signature(function).parameters["initiator"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _run_count() -> int:
    async with TestSessionLocal() as session:
        return (await session.execute(select(func.count()).select_from(ExecutionRun))).scalar_one()


def _write_kwargs(**overrides) -> dict:
    return {
        "device_id": uuid.uuid4(),
        "driver_id": uuid.uuid4(),
        "driver_sha256": "sha",
        "action": "status",
        "user_id": uuid.uuid4(),
        "input_params": {},
        **overrides,
    }


async def test_a_run_written_without_an_initiator_is_refused():
    async with TestSessionLocal() as session:
        with pytest.raises(TypeError, match="initiator"):
            await create_execution_run(session, **_write_kwargs())
        with pytest.raises(TypeError, match="initiator"):
            await run_driver_action(session, {}, {}, "status", uuid.uuid4())
    assert await _run_count() == 0


@pytest.mark.parametrize("value", ["operator", "", "USER", "unknown", RunInitiator.UNKNOWN])
async def test_an_initiator_outside_the_set_or_unknown_is_refused_before_any_write(value):
    async with TestSessionLocal() as session:
        with pytest.raises(ValueError):
            await create_execution_run(session, **_write_kwargs(), initiator=value)
    assert await _run_count() == 0


async def test_retried_by_goes_with_the_retry_initiator_only():
    admin = uuid.uuid4()
    async with TestSessionLocal() as session:
        with pytest.raises(ValueError, match="retried_by"):
            await create_execution_run(session, **_write_kwargs(), initiator=RunInitiator.RETRY)
        for value in WRITTEN_VALUES:
            if value == "retry":
                continue
            with pytest.raises(ValueError, match="retried_by"):
                await create_execution_run(
                    session, **_write_kwargs(), initiator=value, retried_by=admin
                )
        assert await _run_count() == 0
        run = await create_execution_run(
            session, **_write_kwargs(), initiator=RunInitiator.RETRY, retried_by=admin
        )
    assert (run.initiator, run.retried_by) == ("retry", admin)


@pytest.mark.parametrize(
    ("initiator", "retried_by"),
    [(RunInitiator.RETRY, None), (RunInitiator.USER, uuid.uuid4())],
    ids=["retry-without-admin", "admin-without-retry"],
)
async def test_run_driver_action_passes_retried_by_through(monkeypatch, initiator, retried_by):
    """`run_driver_action` hands `retried_by` to `create_execution_run` as given, so a
    pair the rule refuses is refused through it too, before any row or driver call."""
    sandbox = MagicMock()
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    device = {
        "id": str(uuid.uuid4()),
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "connection_type": "Management",
        "field_data": {},
        "name": "dev",
    }
    async with TestSessionLocal() as session:
        with pytest.raises(ValueError, match="retried_by"):
            await run_driver_action(
                session,
                device,
                {},
                "status",
                uuid.uuid4(),
                initiator=initiator,
                retried_by=retried_by,
            )
    assert await _run_count() == 0
    sandbox.assert_not_called()


@pytest.mark.parametrize("value", WRITTEN_VALUES)
async def test_every_value_a_writer_names_is_stored_and_answered(value):
    """Each value, given as the enum member or as its text, is stored as its text and
    answered as such, `retried_by` null except on a retry."""
    admin = uuid.uuid4() if value == "retry" else None
    async with TestSessionLocal() as session:
        by_member = await create_execution_run(
            session, **_write_kwargs(), initiator=RunInitiator(value), retried_by=admin
        )
        by_text = await create_execution_run(
            session, **_write_kwargs(), initiator=value, retried_by=admin
        )
    async with TestSessionLocal() as session:
        stored = (
            await session.execute(
                select(ExecutionRun.initiator, ExecutionRun.retried_by).order_by(ExecutionRun.id)
            )
        ).all()
    assert sorted(stored) == [(value, admin), (value, admin)]
    for run in (by_member, by_text):
        answer = ExecutionRunResponse.model_validate(run).model_dump(mode="json")
        assert answer["initiator"] == value
        assert answer["retried_by"] == (str(admin) if admin else None)


def _raw_row(**overrides) -> ExecutionRun:
    fields = {
        "device_id": uuid.uuid4(),
        "driver_id": uuid.uuid4(),
        "driver_sha256": "sha",
        "action": "status",
        "status": "PENDING",
        "user_id": uuid.uuid4(),
        "input_params": {},
        **overrides,
    }
    return ExecutionRun(**fields)


@pytest.mark.parametrize("value", ALL_VALUES)
async def test_the_column_takes_each_of_the_nine_values(value):
    async with TestSessionLocal() as session:
        session.add(_raw_row(initiator=value))
        await session.commit()
    assert await _run_count() == 1


@pytest.mark.parametrize("overrides", [{}, {"initiator": None}, {"initiator": "operator"}])
async def test_the_column_refuses_a_row_without_a_value_of_the_set(overrides):
    async with TestSessionLocal() as session:
        session.add(_raw_row(**overrides))
        with pytest.raises(IntegrityError):
            await session.commit()
    assert await _run_count() == 0


# --- The routes, through the real app and a real JWT --------------------------------

DEVICE_ID = uuid.uuid4()
DRIVER_ID = uuid.uuid4()
TEMPLATE_ID = uuid.uuid4()
BODY_USER = uuid.uuid4()
CALLER = uuid.uuid4()
INTERNAL_TOKEN = "initiator-test-internal-token"


def _bearer(**claims) -> dict:
    token = jwt.encode(
        {"sub": str(CALLER), "username": "caller", "role": "admin", **claims},
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client(monkeypatch):
    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    device = {
        "id": str(DEVICE_ID),
        "driver_id": str(DRIVER_ID),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(TEMPLATE_ID),
        "field_data": {},
        "name": "dev",
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        ex_router, "fetch_template", AsyncMock(return_value={"id": str(TEMPLATE_ID)})
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "validate_device_config", lambda *a, **k: None)
    monkeypatch.setattr(ex_service, "validate_device_config_with_schema", lambda *a, **k: None)
    sandbox = MagicMock(return_value={"success": True, "output": "ok", "duration_ms": 1})
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


async def _rows() -> list[ExecutionRun]:
    async with TestSessionLocal() as session:
        return list(
            (await session.execute(select(ExecutionRun).order_by(ExecutionRun.created_at)))
            .scalars()
            .all()
        )


EXECUTE_BODY = {"device_id": str(DEVICE_ID), "user_id": str(BODY_USER), "action": "status"}


async def test_the_device_check_records_device_check(client):
    # The device check: three runs, each `device_check`, under the body's user.
    resp = await client.post(
        "/device-check",
        json={"device_id": str(DEVICE_ID), "user_id": str(BODY_USER)},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200, resp.text
    order = ["login", "status", "logout"]
    rows = sorted(await _rows(), key=lambda r: order.index(r.action))
    assert [(r.action, r.initiator, r.user_id, r.retried_by) for r in rows] == [
        ("login", "device_check", BODY_USER, None),
        ("status", "device_check", BODY_USER, None),
        ("logout", "device_check", BODY_USER, None),
    ]


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({}, "user"),
        ({"auth_source": "api_token"}, "api_token"),
        ({"auth_source": "local"}, "user"),
        ({"auth_source": "API_TOKEN"}, "user"),
        ({"auth_source": " api_token"}, "user"),
        ({"auth_source": ["api_token"]}, "user"),
        ({"auth_source": None}, "user"),
    ],
    ids=["login", "api-token", "local", "upper-case", "padded", "list", "null"],
)
async def test_an_execute_records_a_user_or_an_api_token(client, claims, expected):
    resp = await client.post("/execute", json=EXECUTE_BODY, headers=_bearer(**claims))
    assert resp.status_code == 201, resp.text
    assert (resp.json()["initiator"], resp.json()["retried_by"]) == (expected, None)
    (row,) = await _rows()
    assert (row.initiator, row.user_id, row.retried_by) == (expected, CALLER, None)


async def test_the_internal_execute_records_a_scheduled_apply(client):
    resp = await client.post(
        "/execute/internal",
        json={**EXECUTE_BODY, "action": "configure", "method_kwargs": {"hostname": "a"}},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 201, resp.text
    assert (resp.json()["initiator"], resp.json()["retried_by"]) == ("scheduled_apply", None)
    (row,) = await _rows()
    assert (row.initiator, row.user_id, row.retried_by) == ("scheduled_apply", BODY_USER, None)


@pytest.mark.parametrize("original", ["user", "health_poll", "retry"])
async def test_a_retry_keeps_the_user_and_records_the_admin(client, original):
    """CFG-RUN-5: the new run keeps the original's user; its initiator is `retry` and
    `retried_by` the retrying admin, whatever started the original (a retry of a retry
    names the latest admin)."""
    owner = uuid.uuid4()
    async with TestSessionLocal() as session:
        run = await create_execution_run(
            session,
            **_write_kwargs(device_id=DEVICE_ID, user_id=owner),
            initiator=original,
            retried_by=uuid.uuid4() if original == "retry" else None,
        )
        await ex_service.update_execution_run(session, run, "FAILED", error="boom")
    resp = await client.post(f"/runs/{run.id}/retry", headers=_bearer())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["initiator"], body["user_id"], body["retried_by"]) == (
        "retry",
        str(owner),
        str(CALLER),
    )
    new = next(r for r in await _rows() if r.id != run.id)
    assert (new.initiator, new.user_id, new.retried_by) == ("retry", owner, CALLER)


async def test_every_run_answer_carries_the_initiator(client):
    resp = await client.post("/execute", json=EXECUTE_BODY, headers=_bearer())
    run_id = resp.json()["id"]
    detail = await client.get(f"/runs/{run_id}", headers=_bearer())
    listing = await client.get("/runs", headers=_bearer())
    assert detail.status_code == 200 and listing.status_code == 200
    assert (detail.json()["initiator"], detail.json()["retried_by"]) == ("user", None)
    assert [(i["initiator"], i["retried_by"]) for i in listing.json()["items"]] == [("user", None)]


# --- The list filters ---------------------------------------------------------------

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)
DEVICE_A = uuid.uuid4()
DEVICE_B = uuid.uuid4()
RES_1 = uuid.uuid4()
ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}


async def _seed_list() -> list[dict]:
    """Three runs of every value: on device A and on device B under RES_1, and on
    device A with no reservation; statuses alternate, an hour apart; returns each
    row's fields."""
    rows = []
    async with TestSessionLocal() as session:
        for i, (value, copy) in enumerate(itertools.product(ALL_VALUES, range(3))):
            fields = {
                "id": uuid.uuid4(),
                "device_id": DEVICE_B if copy == 1 else DEVICE_A,
                "reservation_id": None if copy == 2 else RES_1,
                "status": "SUCCESS" if i % 2 else "FAILED",
                "created_at": T0 + timedelta(hours=i),
                "initiator": value,
                "retried_by": uuid.uuid4() if value == "retry" else None,
            }
            session.add(_raw_row(**fields))
            rows.append(fields)
        await session.commit()
    return rows


OTHER_FILTERS = {
    "none": ({}, lambda r: True),
    "device_id": ({"device_id": str(DEVICE_B)}, lambda r: r["device_id"] == DEVICE_B),
    "reservation_id": ({"reservation_id": str(RES_1)}, lambda r: r["reservation_id"] == RES_1),
    "status": ({"status": "FAILED"}, lambda r: r["status"] == "FAILED"),
    "created_after": (
        {"created_after": (T0 + timedelta(hours=5)).isoformat()},
        lambda r: r["created_at"] >= T0 + timedelta(hours=5),
    ),
    "created_before": (
        {"created_before": (T0 + timedelta(hours=11)).isoformat()},
        lambda r: r["created_at"] < T0 + timedelta(hours=11),
    ),
}
INITIATOR_FILTERS = {
    "one": ({"initiator": ["health_poll"]}, lambda v: v == "health_poll"),
    "any-of": (
        {"initiator": ["wiring", "user", "unknown"]},
        lambda v: v in ("wiring", "user", "unknown"),
    ),
    "exclude-polls": (
        {"exclude_initiator": ["health_poll", "device_check"]},
        lambda v: v not in ("health_poll", "device_check"),
    ),
    "both": (
        {"initiator": ["wiring", "health_poll"], "exclude_initiator": ["health_poll"]},
        lambda v: v == "wiring",
    ),
    "exclude-all": ({"exclude_initiator": list(ALL_VALUES)}, lambda v: False),
}


@pytest.mark.parametrize("other", OTHER_FILTERS, ids=list(OTHER_FILTERS))
@pytest.mark.parametrize("by_initiator", INITIATOR_FILTERS, ids=list(INITIATOR_FILTERS))
async def test_the_initiator_filters_alone_and_with_every_other_filter(other, by_initiator):
    rows = await _seed_list()
    other_params, other_keep = OTHER_FILTERS[other]
    initiator_params, initiator_keep = INITIATOR_FILTERS[by_initiator]
    expected = [
        r["id"]
        for r in sorted(rows, key=lambda r: r["created_at"], reverse=True)
        if other_keep(r) and initiator_keep(r["initiator"])
    ]
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            whole = await ac.get("/runs", params={**other_params, **initiator_params, "limit": 500})
            page = await ac.get(
                "/runs", params={**other_params, **initiator_params, "limit": 2, "skip": 1}
            )
    finally:
        app.dependency_overrides.clear()
    assert whole.status_code == 200, whole.text
    assert [uuid.UUID(i["id"]) for i in whole.json()["items"]] == expected
    assert whole.json()["total"] == len(expected)
    assert page.json()["total"] == len(expected)
    assert [uuid.UUID(i["id"]) for i in page.json()["items"]] == expected[1:3]


@pytest.mark.parametrize("param", ["initiator", "exclude_initiator"])
@pytest.mark.parametrize("value", ["operator", "", "HEALTH_POLL", "health-poll"])
async def test_an_initiator_outside_the_set_is_422(param, value):
    await _seed_list()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            resp = await ac.get("/runs", params={param: ["wiring", value]})
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 422, resp.text
    (item,) = resp.json()["detail"]
    assert item["loc"] == ["query", param, 1]


@pytest.mark.parametrize(
    ("params", "keep"),
    [
        ({}, lambda v: True),
        ({"initiator": ["wiring"]}, lambda v: v == "wiring"),
        ({"exclude_initiator": ["wiring"]}, lambda v: v != "wiring"),
    ],
    ids=["no-filter", "initiator", "exclude"],
)
async def test_a_non_admins_initiator_filter_only_narrows_the_visible_runs(
    monkeypatch, params, keep
):
    """CFG-RUN-2 and CFG-RUN-3: the owner's list of RES_1 holds only runs on the one
    device they may see, and the initiator filters narrow that list; no filter brings
    back a run on the hidden device or outside the reservation."""
    rows = await _seed_list()
    user = {"sub": str(uuid.uuid4()), "username": "alice", "role": "user"}
    monkeypatch.setattr(ex_router, "_user_owns_reservation", AsyncMock(return_value=True))
    monkeypatch.setattr(
        device_visibility, "resolve_caller_visibility", AsyncMock(return_value={DEVICE_A})
    )
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            resp = await ac.get(
                "/runs",
                params={"reservation_id": str(RES_1), "limit": 500, **params},
                headers={"Authorization": "Bearer t"},
            )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    expected = {
        r["id"]
        for r in rows
        if r["device_id"] == DEVICE_A and r["reservation_id"] == RES_1 and keep(r["initiator"])
    }
    assert expected
    assert {uuid.UUID(i["id"]) for i in resp.json()["items"]} == expected
    assert resp.json()["total"] == len(expected)
