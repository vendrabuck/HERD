"""No pooled connection is held while a driver runs (issue #2386, CFG-EXEC-24).

Two halves. The first runs every way a driver call is started on a service whose pool has
ONE connection: while the call is out, a run list request answers, which it can do only
when the call's own session gave that connection back. A cache miss's download and schema
read, and a retry's reads of its peers, are judged by the pool's own count.

The second reads the source, for a call no test drives: in every function that is given or
opens a session, the last thing done with it before each driver call must be one of `ENDS`,
which leave it in no transaction. Its limits: it knows a session by the name `db` and a
driver call by the names in `DRIVER_CALLS`, so either under another name is not seen; and
it orders calls by source position inside one function, with a loop's body also judged as
coming after itself, and does not follow control flow. `conftest.py` judges every call this
suite makes while it runs, by whatever name.
"""

import ast
import asyncio
import hashlib
import io
import tarfile
import threading
import uuid
from pathlib import Path

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import ExecutionRun
from app.routers import executions
from app.routers.executions import get_current_user_payload
from app.services import driver_loader, driver_sandbox, health_scheduler, nats_consumer
from app.services import execution_service as ex_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from tests._port_clearance import cleared

DEVICE_ID, DRIVER_ID, USER_ID, RES_ID = (uuid.uuid4() for _ in range(4))
TOKEN = "internal-token-of-this-test"
WAIT_SECONDS = 30


def _package() -> bytes:
    source = "class Driver:\n    def __init__(self, context):\n        self.context = context\n"
    methods = ("login", "logout", "status", "backup", "configure")
    source += "".join(
        f"\n    def {name}(self, **kwargs):\n        return {{}}\n" for name in methods
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(source)
        tf.addfile(info, io.BytesIO(source.encode()))
    return buf.getvalue()


PACKAGE = _package()
DEVICE = {
    "id": str(DEVICE_ID),
    "name": "slow",
    "template_id": str(uuid.uuid4()),
    "driver_id": str(DRIVER_ID),
    "driver_sha256": hashlib.sha256(PACKAGE).hexdigest(),
    "driver_filename": "driver.tar.gz",
    "connection_type": "Management",
    "field_data": {},
}


class _Lab:
    """A service with a pool of one, a driver whose calls each wait to be let go, and the
    pool's count of connections in use at every other wait."""

    def __init__(self, engine):
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.entered, self.let_go = threading.Semaphore(0), threading.Semaphore(0)
        self.in_use: dict[str, list[int]] = {}
        self.driven: list[str] = []
        self.answers: list[dict] = []

    def waits_on(self, what: str) -> None:
        self.in_use.setdefault(what, []).append(self.engine.pool.checkedout())

    def drive(self, driver_path=None, action=None, *args, **kwargs):
        self.driven.append(action)
        self.entered.release()
        if not self.let_go.acquire(timeout=WAIT_SECONDS):
            raise RuntimeError("the test never let the driver go on")
        answer = self.answers.pop(0) if self.answers else {"success": True, "output": {}}
        return {"duration_ms": 1, **answer}


@pytest.fixture
async def lab(monkeypatch, tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/execution.db",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=3,
    )
    lab = _Lab(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async def device(device_id):
        lab.waits_on("device")
        return DEVICE

    async def template(template_id):
        lab.waits_on("template")
        return {"id": DEVICE["template_id"], "sections": []}

    async def download(driver_id):
        lab.waits_on("download")
        return PACKAGE

    def schema(driver_dir, *, driver_id):
        lab.waits_on("schema")
        return None

    for module in (ex_service, executions, health_scheduler):
        monkeypatch.setattr(module, "fetch_device", device)
        if hasattr(module, "fetch_template"):
            monkeypatch.setattr(module, "fetch_template", template)
    monkeypatch.setattr(ex_service, "execute_driver_method", lab.drive)
    monkeypatch.setattr(driver_sandbox, "execute_driver_method", lab.drive)
    monkeypatch.setattr(driver_sandbox, "prepare_driver_dependencies", lambda path: "not needed")
    monkeypatch.setattr(driver_loader, "download_driver_package", download)
    monkeypatch.setattr(driver_loader, "extract_config_schema_json", schema)
    monkeypatch.setattr(nats_consumer, "WIRING_DRIVER_INITIAL_DELAY", 0)
    monkeypatch.setattr(settings, "driver_cache_path", str(tmp_path / "drivers"))
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    health_scheduler._template_cache.clear()

    async def get_session():
        async with lab.sessions() as session:
            yield session

    admin = {"sub": str(USER_ID), "username": "admin", "role": "admin"}
    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_current_user_payload] = lambda: admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        lab.client = client
        yield lab
    app.dependency_overrides.clear()
    health_scheduler._template_cache.clear()
    await engine.dispose()


# --- every way a driver call is started ----------------------------------------------


def _body(action, **extra):
    return {"device_id": str(DEVICE_ID), "action": action, "user_id": str(USER_ID), **extra}


async def _posted(lab, path, body=None, **kwargs):
    resp = await lab.client.post(path, json=body, **kwargs)
    assert resp.status_code in (200, 201), resp.text


async def _retry(lab):
    run_id = uuid.uuid4()
    async with lab.sessions() as s:
        s.add(
            ExecutionRun(
                id=run_id,
                device_id=DEVICE_ID,
                driver_id=DRIVER_ID,
                driver_sha256="sha",
                action="status",
                status="FAILED",
                user_id=USER_ID,
                initiator="user",
                input_params={"dry_run": False},
            )
        )
        await s.commit()
    await _posted(lab, f"/runs/{run_id}/retry")


async def _poll(lab):
    async with lab.sessions() as s:
        s.add(DeviceHealthStatus(device_id=DEVICE_ID))
        await s.commit()
    await health_scheduler.fire_poll(lab.sessions, DEVICE_ID, 60)
    async with lab.sessions() as s:
        assert (await s.get(DeviceHealthStatus, DEVICE_ID)).last_status == "HEALTHY"


async def _recipe_step(lab):
    template = {"driver_id": str(DRIVER_ID), "driver_sha256": "sha"}
    async with lab.sessions() as db:
        await nats_consumer._run_recipe_step(
            db, DEVICE_ID, template, "create_instance", USER_ID, {}, RES_ID, "/d", {}, set()
        )


async def _connect(lab):
    """The first two attempts fail: a connection is not held through a retry either."""
    lab.answers = [{"success": False, "error": "busy"}] * 2
    async with lab.sessions() as db:
        await nats_consumer._apply_one_port_action(
            db,
            "connect_ports",
            "/d",
            {},
            set(),
            DEVICE_ID,
            DRIVER_ID,
            "sha",
            RES_ID,
            "1",
            "2",
            None,
            clearance=cleared("connect_ports", DEVICE_ID, "1", "2"),
        )


INTERNAL = {"headers": {"X-Internal-Token": TOKEN}}
CONFIGURE = {"method_kwargs": {}}
SESSION_CALLS = ["login", "status", "logout"]
WAYS = {
    **{
        action: (lambda lab, action=action: _posted(lab, "/execute", _body(action)), [action])
        for action in (*SESSION_CALLS, "backup")
    },
    "configure": (
        lambda lab: _posted(lab, "/execute", _body("configure", **CONFIGURE)),
        ["configure"],
    ),
    "configure_dry_run": (
        lambda lab: _posted(lab, "/execute", _body("configure", dry_run=True, **CONFIGURE)),
        ["configure"],
    ),
    "scheduled_configure": (
        lambda lab: _posted(lab, "/execute/internal", _body("configure", **CONFIGURE), **INTERNAL),
        ["configure"],
    ),
    "device_check": (
        lambda lab: _posted(lab, "/device-check", _body("status"), **INTERNAL),
        SESSION_CALLS,
    ),
    "retry": (_retry, ["status"]),
    "health_poll": (_poll, SESSION_CALLS),
    "recipe_step": (_recipe_step, ["create_instance"]),
    "wiring_action_and_its_retries": (_connect, ["connect_ports"] * 3),
}


@pytest.mark.parametrize("way", WAYS)
async def test_the_pools_one_connection_is_free_while_a_driver_call_is_out(lab, way):
    start, calls = WAYS[way]
    going = asyncio.create_task(start(lab))
    try:
        for number, action in enumerate(calls, start=1):
            assert await asyncio.to_thread(lab.entered.acquire, timeout=WAIT_SECONDS)
            assert lab.driven == calls[:number], action
            listed = await lab.client.get("/runs")
            assert listed.status_code == 200, listed.text
            assert listed.json()["items"][0]["action"] == action
            lab.let_go.release()
    finally:
        lab.let_go.release(10)
        await going
    async with lab.sessions() as s:
        runs = (await s.execute(select(ExecutionRun.status))).scalars().all()
    assert set(runs) <= {"SUCCESS", "FAILED"}
    assert all(set(in_use) == {0} for in_use in lab.in_use.values()), lab.in_use
    if way not in ("recipe_step", "wiring_action_and_its_retries"):
        assert set(lab.in_use) == {"device", "template", "download", "schema"}


# --- the source ----------------------------------------------------------------------

APP = Path(__file__).resolve().parent.parent / "app"

DRIVER_CALLS = {
    "to_thread",
    "execute_driver_method",
    "prepare_driver_dependencies",
    "_run_sandbox",
    "_prepare_driver_dependencies",
    "_run_driver_with_retry",
    "_SchemaExtraction",
    "download_driver_package",
    "judge_on_a_worker",
}
# Each leaves the session it is given in no transaction; the first half and
# test_run_result_write.py show it.
ENDS = {
    "end_read_transaction",
    "create_execution_run",
    "update_execution_run",
    "store_run_result",
    "latest_start",
}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def _uses_session(call: ast.Call) -> bool:
    given = [*call.args, *(keyword.value for keyword in call.keywords)]
    if isinstance(call.func, ast.Attribute):
        given.append(call.func.value)
    return any(isinstance(node, ast.Name) and node.id == "db" for node in given)


def _own_calls(fn: ast.AST) -> list[ast.Call]:
    """The calls of `fn` itself, not of a function defined in it, in source order."""
    found, pending = [], list(ast.iter_child_nodes(fn))
    while pending:
        node = pending.pop()
        if isinstance(node, FUNCTIONS):
            continue
        if isinstance(node, ast.Call):
            found.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return sorted(found, key=lambda call: (call.lineno, call.col_offset))


def _has_session(fn: ast.AST) -> bool:
    if any(arg.arg == "db" for arg in (*fn.args.args, *fn.args.kwonlyargs)):
        return True
    return any(
        isinstance(node, ast.withitem)
        and isinstance(node.optional_vars, ast.Name)
        and node.optional_vars.id == "db"
        for node in ast.walk(fn)
    )


def _calls_inside_a_transaction(tree: ast.Module) -> list[tuple[str, str, str]]:
    """(function, driver call, what was last done with the session) of each call that may
    find its session in a transaction."""
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) or not _has_session(fn):
            continue
        calls = _own_calls(fn)
        loops = [n for n in ast.walk(fn) if isinstance(n, ast.For | ast.AsyncFor | ast.While)]
        for call in (c for c in calls if _name(c) in DRIVER_CALLS):
            before = [c for c in calls if _uses_session(c) and c.lineno < call.lineno]
            last = [_name(before[-1]) if before else "nothing"]
            for loop in loops:
                inside = [
                    c
                    for c in calls
                    if _uses_session(c) and loop.lineno <= c.lineno <= loop.end_lineno
                ]
                if loop.lineno <= call.lineno <= loop.end_lineno and inside:
                    if inside[0].lineno > call.lineno:  # the round before ends with this
                        last.append(_name(inside[-1]))
            found += [(fn.name, _name(call), used) for used in last if used not in ENDS]
    return found


def test_no_driver_call_in_the_source_follows_an_open_transaction():
    found, judged = [], set()
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        found += [(path.name, *hit) for hit in _calls_inside_a_transaction(tree)]
        for fn in ast.walk(tree):
            if isinstance(fn, ast.AsyncFunctionDef) and _has_session(fn):
                if any(_name(c) in DRIVER_CALLS for c in _own_calls(fn)):
                    judged.add(fn.name)
    assert found == []
    # The functions with a session and a driver call today; a scan that lost sight of one
    # judges nothing.
    assert judged == {
        "_apply_l2_memberships",
        "_apply_one_port_action",
        "_drive_vlan_call",
        "_apply_wiring_pairs",
        "_drive_l3_route",
        "_drive_run",
        "_log_in_to_l3_switch",
        "_log_out_of_l3_switch",
        "_run_recipe_step",
        "_run_vlan_definition_op",
        "load_driver",
    }


def test_every_result_of_a_driver_call_goes_through_the_one_writer():
    """`update_execution_run` gives up at its first failure, so it is for the writes before
    a driver has answered (CFG-EXEC-25): anywhere else it is a result that a lost connection
    loses. Every function that writes a run's row and then starts a driver stores what came
    of it with `store_run_result`. All of them go through one statement. Names only: a
    writer called by another name is not seen."""
    statements, writes, starts, stores = [], set(), set(), set()
    for path in sorted(APP.rglob("*.py")):
        for fn in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            calls = _own_calls(fn)
            called = {_name(call) for call in calls}
            statements += [
                fn.name
                for call in calls
                if _name(call) == "update" and "ExecutionRun" in map(ast.unparse, call.args)
            ]
            if "update_execution_run" in called:
                writes.add(fn.name)
            if "store_run_result" in called:
                stores.add(fn.name)
            if "create_execution_run" in called and called & DRIVER_CALLS:
                starts.add(fn.name)
    assert statements == ["_move_unfinished"]
    # `_drive_run` is given its row, and writes to it before its call too.
    assert writes == {"_drive_run", "store_run_result"}
    assert "_apply_one_port_action" in starts
    assert starts | {"_drive_run"} <= stores


@pytest.mark.parametrize(
    "body, last",
    [
        ("await db.execute(q)\n    await _run_sandbox(p)", ["execute"]),
        (
            "await create_execution_run(db)\n    await db.refresh(r)\n    await to_thread(f)",
            ["refresh"],
        ),
        ("await is_active(db, 1)\n    await _run_driver_with_retry(p)", ["is_active"]),
        ("await read(session=db)\n    await _run_sandbox(p)", ["read"]),
        ("await _run_sandbox(p)", ["nothing"]),
        (
            "await create_execution_run(db)\n    for x in y:\n"
            "        await _run_sandbox(p)\n        await db.execute(q)",
            ["execute"],
        ),
        ("await end_read_transaction(db)\n    await _run_sandbox(p)", []),
        ("run = await create_execution_run(db)\n    await _run_driver_with_retry(p)", []),
        (
            "for x in y:\n        await db.execute(q)\n"
            "        await create_execution_run(db)\n        await _run_sandbox(p)",
            [],
        ),
        ("await db.execute(q)", []),
    ],
)
def test_the_scan_sees_a_call_after_an_open_transaction_and_no_other(body, last):
    tree = ast.parse(f"async def drives(db):\n    {body}\n")
    assert [used for _, _, used in _calls_inside_a_transaction(tree)] == last
