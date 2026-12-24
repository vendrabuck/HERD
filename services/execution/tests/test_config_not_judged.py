"""A `configure` whose arguments the registry's schema cannot judge within a judgment's
bounds (CFG-SCHEMA-17, CFG-EXEC-10), through the real `POST /execute` and
`POST /execute/internal` with a real token.

The run ends FAILED with the one fixed text, which is the 422's detail too, and the
driver is never called; no value of the configuration reaches the answer, the row's
error, or a log line. A configuration is judged on a worker thread, and its request holds
no database connection meanwhile. The driver publishes no schema here unless a test says
so.
"""

import asyncio
import threading
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.services import execution_service as ex_service
from app.services.driver_loader import get_driver_config_schema
from herd_common import device_config
from herd_common.device_config import CONFIG_NOT_JUDGED_TEXT
from herd_common.logging import JSONFormatter
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "cfg-marker-5e1a"
DEVICE_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
# A name the mask of CFG-EXEC-10 would cut if it covered the prefix.
NAME = "core key switch"
NOT_JUDGED = f"device '{NAME}': {CONFIG_NOT_JUDGED_TEXT}"
CONFIG = {"hostname": MARKER, "vlan": 10}
# How long a wait in a test may last before the test fails instead of hanging.
HANG_SECONDS = 20.0

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def _override_get_db():
    async with Session() as session:
        yield session


def _user_headers() -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": USER_ID,
            "username": "holder",
            "role": "user",
            "type": "access",
            "exp": int(datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp()),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def sandbox(monkeypatch) -> MagicMock:
    """Everything around the validation faked; the validators and the token checks real."""
    device = {
        "id": DEVICE_ID,
        "name": NAME,
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": TEMPLATE_ID,
    }
    template = {"id": TEMPLATE_ID, "sections": []}
    called = MagicMock(return_value={"success": True, "output": None, "duration_ms": 1})
    monkeypatch.setattr(settings, "internal_api_token", "internal-token-of-this-test")
    monkeypatch.setattr(ex_router, "_user_has_acl_manage", AsyncMock(return_value=True))
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value=template))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "execute_driver_method", called)
    return called


@pytest.fixture
async def client(sandbox):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _post(client: AsyncClient, path: str, config: dict):
    headers = (
        _user_headers()
        if path == "/execute"
        else {"X-Internal-Token": "internal-token-of-this-test"}
    )
    body = {
        "device_id": DEVICE_ID,
        "action": "configure",
        "user_id": USER_ID,
        "method_kwargs": config,
    }
    return await client.post(path, json=body, headers=headers)


async def _only_run() -> ExecutionRun:
    async with Session() as session:
        [run] = (await session.execute(select(ExecutionRun))).scalars().all()
    return run


def _log_text(records) -> str:
    """Every captured line as the service's formatter writes it, except aiosqlite's
    (bound SQL parameters of the test-only driver)."""
    formatter = JSONFormatter("execution")
    return "\n".join(formatter.format(r) for r in records if not r.name.startswith("aiosqlite"))


@pytest.mark.parametrize("published", [None, {"type": "object"}], ids=["none", "published"])
@pytest.mark.parametrize("path", ["/execute", "/execute/internal"])
async def test_a_configure_past_the_budget_ends_failed_with_the_fixed_text(
    client, sandbox, monkeypatch, caplog, path, published
):
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", 1)
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=published))
    with caplog.at_level("DEBUG"):
        resp = await _post(client, path, CONFIG)
    assert (resp.status_code, resp.json()) == (422, {"detail": NOT_JUDGED})
    run = await _only_run()
    assert (run.status, run.error) == ("FAILED", NOT_JUDGED)
    sandbox.assert_not_called()
    assert MARKER not in _log_text(caplog.records)


async def test_a_configure_with_more_fields_than_a_judgment_covers_is_refused(client, sandbox):
    """The budget as it is, on the one connection type a `configure` is taken for."""
    resp = await _post(client, "/execute", {f"field-{i}": i for i in range(140_000)})
    assert (resp.status_code, resp.json()) == (422, {"detail": NOT_JUDGED})
    sandbox.assert_not_called()


async def test_a_configure_is_judged_on_a_worker_thread(client, sandbox, monkeypatch):
    """The judgment is held at its first clock reading until another request has been
    answered."""
    begun, let_go = threading.Event(), threading.Event()
    released: list[bool] = []

    def held_clock() -> float:
        begun.set()
        released.append(let_go.wait(HANG_SECONDS))
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    configuring = asyncio.create_task(_post(client, "/execute", CONFIG))
    async with asyncio.timeout(HANG_SECONDS):
        while not begun.is_set():
            await asyncio.sleep(0.01)
    health = await client.get("/health")
    judged_meanwhile = not configuring.done()
    let_go.set()
    configured = await configuring
    assert health.status_code == 200, health.text
    assert judged_meanwhile
    assert released == [True]
    assert (configured.status_code, configured.json()["status"]) == (201, "SUCCESS")
    sandbox.assert_called_once()


async def test_a_configure_being_judged_holds_no_database_connection(
    client, sandbox, monkeypatch, tmp_path
):
    """On a pooled engine: while a configuration is judged, the pool has every
    connection, and the run is still written afterwards."""
    pooled = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runs.db")
    sessions = async_sessionmaker(pooled, expire_on_commit=False)

    async def _pooled_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = _pooled_db
    async with pooled.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # The schema read as the service makes it: it opens the session's transaction.
    monkeypatch.setattr(ex_service, "get_driver_config_schema", get_driver_config_schema)
    begun, let_go = threading.Event(), threading.Event()

    def held_clock() -> float:
        begun.set()
        let_go.wait(HANG_SECONDS)
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    configuring = asyncio.create_task(_post(client, "/execute", CONFIG))
    try:
        async with asyncio.timeout(HANG_SECONDS):
            while not (begun.is_set() and pooled.pool.checkedout() == 0):
                await asyncio.sleep(0.01)
    finally:
        let_go.set()
        configured = await configuring
        async with sessions() as session:
            [run] = (await session.execute(select(ExecutionRun))).scalars().all()
        await pooled.dispose()
    assert (configured.status_code, configured.json()["status"]) == (201, "SUCCESS")
    assert run.status == "SUCCESS"
    sandbox.assert_called_once()
