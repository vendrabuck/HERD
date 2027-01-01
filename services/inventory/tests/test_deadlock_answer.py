"""What a request answers when PostgreSQL refuses one of its statements to end a deadlock
(SQLSTATE 40P01, INV-ERR-1), beside a lock wait that reached its limit (55P03) and errors
that are neither. The error is raised in place of one chosen statement of a real request;
the deadlocks themselves are in `test_bulk_rehearsal_live_pg.py`."""

import logging
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

DEADLOCK = "Another request held what this one needed; nothing was stored. Send it again"
ROW_BUSY = (
    "Another change to this template or hypervisor is in progress; nothing was changed. Try again"
)
HOLD_BUSY = "The template or the hypervisor is held by a change in progress; try again"
TOKEN = {"X-Internal-Token": "test-token"}
VALUE = "s3cr3t-of-a-statement"


@pytest.fixture
async def engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def client(engine, monkeypatch):
    async def session_of_a_request():
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[get_db] = session_of_a_request
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(uuid.UUID(int=1)),
        "role": "admin",
        "username": "a",
    }
    monkeypatch.setattr("app.config.settings.internal_api_token", "test-token")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def lab(engine) -> dict[str, str]:
    """A dynamic template with its driver and hypervisor, a hypervisor nothing names, a
    port template, a device, and a group."""
    common = {"vendor": "V", "model": "M", "sections": []}
    archive = {"filename": "d.zip", "size_bytes": 1, "sha256": "0" * 64, "uploaded_by": "a"}
    hv = {"endpoint": "https://hv", "hypervisor_type": "proxmox", "secret_id": uuid.uuid4()}
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        rows = {
            "driver": DriverPackage(
                name="drv", connection_type="Hypervisor", storage_key="1", **archive
            ),
            "hypervisor": Hypervisor(name="hv", **hv),
            "free hypervisor": Hypervisor(name="free", **hv),
            "group": DeviceGroup(name="No Pool"),
            "port template": DeviceTemplate(name="port", template_type="port", **common),
        }
        db.add_all(rows.values())
        await db.flush()
        rows["dynamic"] = DeviceTemplate(
            name="dyn",
            template_type="dynamic",
            driver_id=rows["driver"].id,
            hypervisor_id=rows["hypervisor"].id,
            **common,
        )
        rows["device"] = Device(
            name="dev", template_id=rows["port template"].id, topology_type="PHYSICAL"
        )
        db.add_all([rows["dynamic"], rows["device"]])
        await db.commit()
        return {name: str(row.id) for name, row in rows.items()}


@contextmanager
def _refusing(engine, sqlstate: str | None, start: str, nth: int = 1, raised=OperationalError):
    """The database refuses the `nth` statement that starts with `start`."""
    met = []

    def refuse(conn, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith(start):
            met.append(statement)
            if len(met) == nth:
                orig = MagicMock(sqlstate=sqlstate, sqlite_errorname=None)
                orig.__str__ = lambda self: VALUE
                raise raised(statement, {}, orig)

    event.listen(engine.sync_engine, "before_cursor_execute", refuse)
    try:
        yield met
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", refuse)
    assert len(met) >= nth, "the request never made the statement"


async def _stored(engine) -> list:
    async with engine.connect() as conn:
        return [(await conn.execute(select(t))).all() for t in Base.metadata.sorted_tables]


# Each place that hands its database error to `refuse_lock_timeout`: the request and the
# statement refused in it. The lock read is the second read of the row.
OF_THE_ADMIN_WRITES = {
    "the lock of a dynamic template update": (
        ("PUT", "/templates/{dynamic}", '{"driver_id": "{driver}"}'),
        ("SELECT device_templates.id", 2),
    ),
    "a template update's commit": (
        ("PUT", "/templates/{port template}", '{"name": "new"}'),
        ("UPDATE device_templates", 1),
    ),
    "the lock of a dynamic template delete": (
        ("DELETE", "/templates/{dynamic}", None),
        ("SELECT device_templates.id", 2),
    ),
    "a template delete": (
        ("DELETE", "/templates/{dynamic}", None),
        ("DELETE FROM device_templates", 1),
    ),
    "the lock of a hypervisor delete": (
        ("DELETE", "/hypervisors/{free hypervisor}", None),
        ("SELECT hypervisors.id", 2),
    ),
    "a hypervisor delete": (
        ("DELETE", "/hypervisors/{free hypervisor}", None),
        ("DELETE FROM hypervisors", 1),
    ),
}
ANSWERS = {
    "55P03": (409, {"detail": ROW_BUSY}),
    "40P01": (409, {"detail": DEADLOCK}),
    "57014": (500, None),
    "40001": (500, None),
    None: (500, None),
}


def _answer(resp) -> tuple:
    if resp.status_code == 500:
        assert resp.text == "Internal Server Error"
        return 500, None
    return resp.status_code, resp.json()


async def _send(client, lab, request, headers=None):
    method, path, body = request
    for name, row_id in lab.items():
        body = body and body.replace(f"{{{name}}}", row_id)
    headers = {"Content-Type": "application/json", **(headers or {})}
    with patch("app.services.live_ledger.live_rows", new=AsyncMock(return_value=0)):
        return await client.request(method, path.format(**lab), headers=headers, content=body)


@pytest.mark.parametrize("sqlstate", ANSWERS)
@pytest.mark.parametrize("place", OF_THE_ADMIN_WRITES)
async def test_an_admin_write_the_database_refuses(client, engine, lab, place, sqlstate):
    request, statement = OF_THE_ADMIN_WRITES[place]
    before = await _stored(engine)
    with _refusing(engine, sqlstate, *statement):
        resp = await _send(client, lab, request)
    assert _answer(resp) == ANSWERS[sqlstate]
    assert await _stored(engine) == before


@pytest.mark.parametrize("sqlstate", ["40P01", "55P03", None])
@pytest.mark.parametrize(
    ("request_", "statement"),
    [
        (("PUT", "/devices/{device}", '{"name": "new"}'), "UPDATE devices"),
        (("DELETE", "/devices/{device}", None), "DELETE FROM devices"),
        (
            ("POST", "/device-groups/{group}/devices/bulk", '{"device_ids": ["{device}"]}'),
            "INSERT INTO device_group_devices",
        ),
    ],
    ids=["a device update", "a device delete", "a bulk add to a group"],
)
async def test_a_write_with_no_mapping_of_its_own(
    client, engine, lab, request_, statement, sqlstate
):
    """A deadlock is worded on every route; a lock wait past a limit is not, as no other
    write sets one."""
    before = await _stored(engine)
    with (
        patch("app.routers.devices.assert_device_deletable", new=AsyncMock()),
        _refusing(engine, sqlstate, statement),
    ):
        resp = await _send(client, lab, request_)
    assert _answer(resp) == ((409, {"detail": DEADLOCK}) if sqlstate == "40P01" else (500, None))
    assert await _stored(engine) == before


@pytest.mark.parametrize(
    ("sqlstate", "answer"),
    [("40P01", (503, {"detail": DEADLOCK})), ("55P03", (500, None)), (None, (500, None))],
)
async def test_a_call_of_another_service_keeps_a_status_it_tries_again(
    client, engine, lab, sqlstate, answer
):
    """Execution gives up an instance on any 4xx, and a deadlock must not end a booking."""
    body = '{"device_ids": ["{device}"], "status": "RESERVED"}'
    before = await _stored(engine)
    with _refusing(engine, sqlstate, "UPDATE devices"):
        resp = await _send(client, lab, ("POST", "/devices/status/batch", body), TOKEN)
    assert _answer(resp) == answer
    assert await _stored(engine) == before


@pytest.mark.parametrize(
    ("sqlstate", "answer"),
    [
        ("55P03", (503, {"detail": HOLD_BUSY})),
        ("40P01", (503, {"detail": DEADLOCK})),
        (None, (500, None)),
    ],
)
async def test_the_hold_read(client, engine, lab, sqlstate, answer):
    path = "/templates/{dynamic}/recipe-hold/{hypervisor}/internal"
    with _refusing(engine, sqlstate, "SELECT hypervisors.id"):
        resp = await _send(client, lab, ("GET", path, None), TOKEN)
    assert _answer(resp) == answer


@pytest.mark.parametrize(
    ("sqlstate", "raised"),
    [
        ("40P01", OperationalError),
        ("57014", OperationalError),
        (None, OperationalError),
        ("23503", IntegrityError),
    ],
)
@pytest.mark.parametrize("statement", ["UPDATE device_config_versions", "UPDATE devices"])
async def test_an_apply_the_device_took_is_not_answered_as_undone(
    client, engine, statement, sqlstate, raised
):
    """The device has the configuration when the record of the immediate apply is refused, so
    the answer does not say to send it again, and it is no 4xx: the page reads a 4xx as
    "nothing changed" (`REFUSES_WITH_4XX_OR_503`, `frontend/src/lib/removalOutcome.ts`). Nor
    is it the run's outcome, as for a version that is gone: the record is missing, the
    device's pointer and the version's run alike, whichever of the two was refused."""
    archive = {"filename": "d.zip", "size_bytes": 1, "sha256": "0" * 64, "uploaded_by": "a"}
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        driver = DriverPackage(name="m", connection_type="Management", storage_key="2", **archive)
        db.add(driver)
        await db.flush()
        template = DeviceTemplate(
            name="managed", vendor="V", model="M", sections=[], driver_id=driver.id
        )
        db.add(template)
        await db.flush()
        device = Device(name="managed", template_id=template.id, topology_type="PHYSICAL")
        db.add(device)
        await db.flush()
        version = DeviceConfigVersion(
            device_id=device.id,
            connection_type="Management",
            config={"vlan": 1},
            created_by=uuid.UUID(int=1),
            version_number=1,
        )
        db.add(version)
        await db.commit()
    before = await _stored(engine)
    execution = AsyncMock()
    execution.__aenter__.return_value = execution
    execution.post.return_value = httpx.Response(
        200, json={"id": str(uuid.UUID(int=3)), "status": "SUCCESS"}
    )
    path = f"/devices/{device.id}/config-versions/{version.id}/apply"
    with (
        patch("app.routers.device_configs.httpx.AsyncClient", return_value=execution),
        _refusing(engine, sqlstate, statement, raised=raised),
    ):
        resp = await client.post(path)
    assert execution.post.await_count == 1
    assert _answer(resp) == (500, None)
    assert await _stored(engine) == before


@pytest.mark.parametrize("raised", [OperationalError, DBAPIError])
async def test_the_log_line_names_the_class_only(client, engine, lab, caplog, raised):
    """Which class a deadlock has is the driver's and SQLAlchemy's choice."""
    caplog.set_level(logging.DEBUG)
    request, statement = OF_THE_ADMIN_WRITES["a template update's commit"]
    with _refusing(engine, "40P01", *statement, raised=raised):
        assert (await _send(client, lab, request)).status_code == 409
    [line] = [r for r in caplog.records if getattr(r, "action", None) == "deadlock_refused"]
    assert line.levelno == logging.WARNING
    text = f"request refused: PostgreSQL ended a deadlock ({raised.__name__})"
    assert (line.getMessage(), line.exc_info) == (text, None)
    for record in caplog.records:
        if record.name.startswith(("app", "herd")):
            assert VALUE not in f"{record.getMessage()} {vars(record)}"
            assert "UPDATE device_templates" not in f"{record.getMessage()} {vars(record)}"
