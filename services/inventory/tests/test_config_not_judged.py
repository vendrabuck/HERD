"""A configuration the registry's schema cannot judge within a judgment's bounds
(CFG-SCHEMA-17), through the real config-version routes with real tokens.

The create and the restore answer 422 with the one fixed text and write no version; the
config reaches neither the answer nor a log line. A config is judged on a worker thread,
and its request holds no database connection meanwhile. Execution publishes no schema here
unless a test says so.
"""

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.routers import device_configs
from app.services import published_schema
from herd_common import device_config
from herd_common.device_config import CONFIG_NOT_JUDGED_TEXT
from herd_common.logging import JSONFormatter
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "cfg-marker-5e1a"
ADMIN_ID = "00000000-0000-0000-0000-000000000001"
USER_ID = "00000000-0000-0000-0000-000000000002"
NAME = "core-1"
NOT_JUDGED = {"detail": f"device '{NAME}': {CONFIG_NOT_JUDGED_TEXT}"}
# How long a wait in a test may last before the test fails instead of hanging.
HANG_SECONDS = 20.0

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


def _routes(count: int) -> dict[str, Any]:
    return {
        "routes": [
            {"destination": f"10.0.{i // 256}.{i % 256}/32", "interface": MARKER}
            for i in range(count)
        ]
    }


def _headers(role: str = "admin") -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": ADMIN_ID if role == "admin" else USER_ID,
            "username": role,
            "role": role,
            "type": "access",
            "exp": int(datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp()),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


async def _override_get_db():
    async with Session() as session:
        yield session


@pytest.fixture
async def client(monkeypatch):
    async def _none(_device_id):
        return []

    async def _manages(user_id, _device_id, _authorization):
        return user_id == USER_ID

    monkeypatch.setattr(device_configs, "find_blocking_reservations_for_device", _none)
    monkeypatch.setattr(device_configs, "_user_can_manage_device", _manages)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    published_schema._invalidate_memo()
    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    published_schema._invalidate_memo()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def device_id(client) -> uuid.UUID:
    return await _a_device(Session)


async def _a_device(sessions: async_sessionmaker) -> uuid.UUID:
    """A device on a Layer 3 driver."""
    async with sessions() as session:
        driver = DriverPackage(
            id=uuid.uuid4(),
            name="l3",
            connection_type="Layer 3 Switch",
            filename="l3.zip",
            storage_key="k",
            uploaded_by="admin",
            sha256="0" * 64,
            size_bytes=1,
        )
        session.add(driver)
        await session.flush()
        template = DeviceTemplate(
            id=uuid.uuid4(), name="t", vendor="v", model="m", sections=[], driver_id=driver.id
        )
        session.add(template)
        await session.flush()
        device = Device(
            id=uuid.uuid4(),
            name=NAME,
            template_id=template.id,
            topology_type="PHYSICAL",
            status="AVAILABLE",
            field_data={},
        )
        session.add(device)
        await session.commit()
        return device.id


async def _versions() -> int:
    async with Session() as session:
        return await session.scalar(select(func.count()).select_from(DeviceConfigVersion))


def _log_text(records) -> str:
    """Every captured line as the service's formatter writes it, except aiosqlite's
    (bound SQL parameters of the test-only driver)."""
    formatter = JSONFormatter("inventory")
    return "\n".join(formatter.format(r) for r in records if not r.name.startswith("aiosqlite"))


@pytest.mark.parametrize("role", ["admin", "user"])
async def test_a_create_past_the_budget_is_a_422_that_quotes_nothing(
    client, device_id, caplog, role
):
    with caplog.at_level("DEBUG"):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": _routes(16_000)},
            headers=_headers(role),
        )
    assert (resp.status_code, resp.json()) == (422, NOT_JUDGED)
    assert await _versions() == 0
    assert MARKER not in _log_text(caplog.records)


async def test_a_large_switch_is_stored(client, device_id):
    config = _routes(1_000)
    resp = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": config}, headers=_headers()
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["config"] == config


async def test_a_restore_past_the_budget_is_a_422_and_writes_no_version(
    client, device_id, monkeypatch, caplog
):
    url = f"/devices/{device_id}/config-versions"
    created = await client.post(url, json={"config": _routes(20)}, headers=_headers())
    assert created.status_code == 201, created.text
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", 100)
    with caplog.at_level("DEBUG"):
        resp = await client.post(
            f"{url}/{created.json()['id']}/restore", json={}, headers=_headers()
        )
    assert (resp.status_code, resp.json()) == (422, NOT_JUDGED)
    assert await _versions() == 1
    assert MARKER not in _log_text(caplog.records)


async def test_a_config_neither_schema_can_judge_is_refused_by_the_registry(
    client, device_id, monkeypatch, caplog
):
    """The published schema's budget is spent, so the registry judges, and its own is
    spent too: the registry's refusal, with the published schema's failure logged."""
    real_client = httpx.AsyncClient
    schema = {"properties": {"routes": {"items": {"type": "object"}}}}

    def _answers(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_schema": True, "schema": schema})

    monkeypatch.setattr(
        "app.services.published_schema.httpx.AsyncClient",
        lambda **kwargs: real_client(**{**kwargs, "transport": httpx.MockTransport(_answers)}),
    )
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", 100)
    with caplog.at_level("DEBUG"):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": _routes(200)},
            headers=_headers(),
        )
    assert (resp.status_code, resp.json()) == (422, NOT_JUDGED)
    log = _log_text(caplog.records)
    assert log.count("published schema could not judge the config within 400000 steps") == 1
    assert MARKER not in log


async def test_a_device_the_caller_may_not_configure_is_refused_with_nothing_judged(
    client, device_id, monkeypatch
):
    async def _manages_nothing(*_args):
        return False

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("a config was judged")

    monkeypatch.setattr(device_configs, "_user_can_manage_device", _manages_nothing)
    monkeypatch.setattr(device_config, "_published_judgment", _forbidden)
    body = {"config": {"routes": []}}
    refused = await client.post(
        f"/devices/{device_id}/config-versions", json=body, headers=_headers("user")
    )
    unknown = await client.post(
        f"/devices/{uuid.uuid4()}/config-versions", json=body, headers=_headers()
    )
    assert (refused.status_code, unknown.status_code) == (403, 404)


async def test_a_create_judges_its_config_on_a_worker_thread(client, device_id, monkeypatch):
    """The judgment is held at its first clock reading until another request has been
    answered."""
    begun, let_go = threading.Event(), threading.Event()
    released: list[bool] = []

    def held_clock() -> float:
        begun.set()
        released.append(let_go.wait(HANG_SECONDS))
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    creating = asyncio.create_task(
        client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": _routes(1)},
            headers=_headers(),
        )
    )
    async with asyncio.timeout(HANG_SECONDS):
        while not begun.is_set():
            await asyncio.sleep(0.01)
    health = await client.get("/health")
    judged_meanwhile = not creating.done()
    let_go.set()
    created = await creating
    assert health.status_code == 200, health.text
    assert judged_meanwhile
    assert released == [True]
    assert created.status_code == 201, created.text
    assert json.loads(created.text)["config"] == _routes(1)


@pytest.mark.parametrize("route", ["create", "restore"])
async def test_a_config_being_judged_holds_no_database_connection(
    client, monkeypatch, tmp_path, route
):
    """On a pooled engine: while a config is judged, and another request waits for its
    turn, the pool has every connection."""
    pooled = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/configs.db")
    sessions = async_sessionmaker(pooled, expire_on_commit=False)

    async def _pooled_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = _pooled_db
    async with pooled.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    url = f"/devices/{await _a_device(sessions)}/config-versions"
    stored = await client.post(url, json={"config": _routes(1)}, headers=_headers())
    assert stored.status_code == 201, stored.text
    begun, let_go = threading.Event(), threading.Event()

    def held_clock() -> float:
        begun.set()
        let_go.wait(HANG_SECONDS)
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    path, body = url, {"config": _routes(1)}
    if route == "restore":
        path, body = f"{url}/{stored.json()['id']}/restore", {}
    writing = [
        asyncio.create_task(client.post(path, json=body, headers=_headers())) for _ in range(2)
    ]
    try:
        async with asyncio.timeout(HANG_SECONDS):
            while not (begun.is_set() and pooled.pool.checkedout() == 0):
                await asyncio.sleep(0.01)
    finally:
        let_go.set()
        answers = await asyncio.gather(*writing)
        await pooled.dispose()
    assert [answer.status_code for answer in answers] == [201, 201]
    assert sorted(answer.json()["version_number"] for answer in answers) == [2, 3]
