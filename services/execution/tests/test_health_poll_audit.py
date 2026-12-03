"""A health poll's driver actions are audited as the nil user (OPS-POLL-7).

fire_poll runs login, status, and logout through the real run_driver_action, with the
driver load, the metadata read, and the sandbox replaced: each action writes one run
whose outcome is the sandbox's answer, attributed to the nil UUID and with no
reservation, and each sandbox call carries the nil UUID in the driver's context. The
poll's own status-row rules are pinned in test_health_scheduler.py; this file pins only
the runs and the calls.
"""

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.services import execution_service as ex_service
from app.services import health_scheduler
from app.services.health_scheduler import fire_poll
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import (
    NIL_USER,
    SECRET_VALUE,
    TEMPLATE_WITH_SECRET,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    read_runs,
    run_input_params,
)

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

DEVICE_ID = uuid.uuid4()
DRIVER_ID = uuid.uuid4()
DEVICE = {
    "id": str(DEVICE_ID),
    "template_id": str(uuid.uuid4()),
    "driver_id": str(DRIVER_ID),
    "driver_sha256": "abc",
    "driver_filename": "d.zip",
    "connection_type": "Management",
    "field_data": {"ip": "10.0.0.5", "password": SECRET_VALUE},
    "name": "polled",
}
# The context the driver must receive, written out: no reservation, the nil user.
POLL_CONTEXT = {
    "HERD_ip": "10.0.0.5",
    "HERD_password": SECRET_VALUE,
    "HERD_device_id": str(DEVICE_ID),
    "HERD_device_name": "polled",
    "HERD_connection_type": "Management",
    "HERD_reservation_id": None,
    "HERD_user_id": "00000000-0000-0000-0000-000000000000",
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    health_scheduler._template_cache.clear()
    yield
    health_scheduler._template_cache.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize(
    "recorder_kwargs, actions",
    [
        ({}, ["login", "status", "logout"]),
        ({"empty_output": True}, ["login", "status", "logout"]),
        ({"fail": ("status",)}, ["login", "status", "logout"]),
        ({"fail": ("login",)}, ["login"]),
    ],
    ids=["healthy", "healthy_empty_output", "status_fails", "login_fails"],
)
async def test_poll_runs_are_audited_as_the_nil_user(monkeypatch, recorder_kwargs, actions):
    """OPS-POLL-7: each poll action writes one run matching its sandbox answer (no
    output for an empty one), owned by the nil user with no reservation, and the
    sandbox gets exactly the keywords run_driver_action passes, the nil user in the
    context; a failed login ends the poll with no status or logout call."""
    async with TestSessionLocal() as db:
        db.add(DeviceHealthStatus(device_id=DEVICE_ID, next_poll_at=datetime.now(timezone.utc)))
        await db.commit()
    monkeypatch.setattr(health_scheduler, "fetch_device", AsyncMock(return_value=DEVICE))
    monkeypatch.setattr(
        health_scheduler, "fetch_template", AsyncMock(return_value=TEMPLATE_WITH_SECRET)
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/poll-driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    recorder = SandboxRecorder(**recorder_kwargs)
    monkeypatch.setattr(ex_service, "execute_driver_method", recorder)

    await fire_poll(TestSessionLocal, DEVICE_ID, 60)

    assert [c.action for c in recorder.calls] == actions
    runs = await read_runs(TestSessionLocal)
    assert sorted(r.action for r in runs) == sorted(actions)
    assert_runs_audit_calls(runs, recorder, duration=True, drops_empty_output=frozenset(actions))
    for run in runs:
        assert (run.device_id, run.driver_id, run.user_id, run.reservation_id) == (
            DEVICE_ID,
            DRIVER_ID,
            NIL_USER,
            None,
        )
        assert run.input_params == run_input_params(POLL_CONTEXT)
    for call in recorder.calls:
        assert_sandbox_call(
            call,
            driver_path="/tmp/poll-driver",
            action=call.action,
            context=POLL_CONTEXT,
            port_a=None,
            port_b=None,
            method_kwargs=None,
            timeout=None,
            dry_run=False,
            driver_metadata={},
            password_keys={"HERD_password"},
            install_dependencies=True,
        )
