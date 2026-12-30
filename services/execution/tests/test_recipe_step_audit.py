"""A dynamic-instance recipe step is audited like every other driver action.

`_run_recipe_step` runs one recipe method (login, create_instance, status,
destroy_instance, logout) in the sandbox and records one ExecutionRun for it: the
sandbox's status, output (none for an empty one), error, duration, and timestamps,
with the hypervisor as the device, the caller's user and reservation, the redacted
context and arguments, and the redelivery dedupe key. The sandbox gets the recipe
timeout and exactly the keywords the step passes. The callers' own decisions (whether
a step counts as done, what a failed create tears down) are pinned in
test_nats_consumer_dynamic.py; this file pins only the run and the call.
"""

import json
import logging
import uuid
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.outbox import OutboxEvent
from app.services.nats_consumer import _run_recipe_step
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import (
    DRIVER_RAISED_ERROR,
    RAISED_MARKER,
    SECRET_VALUE,
    SandboxCallRaised,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    assert_text_stored_nowhere,
    read_runs,
    record_extras,
    redacted,
    run_input_params,
    utc,
)

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

HYPERVISOR_ID = uuid.uuid4()
DRIVER_ID = uuid.uuid4()
TEMPLATE = {"driver_id": str(DRIVER_ID), "driver_sha256": "sha256-recipe"}
USER_ID = uuid.uuid4()
RES_ID = uuid.uuid4()
# The context the recipe receives, written out. It names the hypervisor as the
# device, so the run's window pairs with the call.
RECIPE_CONTEXT = {
    "HERD_device_id": str(HYPERVISOR_ID),
    "HERD_endpoint": "https://hv.invalid:8006",
    "HERD_password": SECRET_VALUE,
    "HERD_name": "vm-1",
}
METHOD_KWARGS = {"instance_ref": "vm-101"}
# A recipe timeout no other timeout has, so a call that drops it or passes another
# value is seen.
RECIPE_TIMEOUT = 4242


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize(
    "recorder_kwargs",
    [{}, {"empty_output": True}, {"fail": ("destroy_instance",)}],
    ids=["succeeds", "succeeds_empty_output", "fails"],
)
async def test_recipe_step_writes_one_run_matching_its_sandbox_call(monkeypatch, recorder_kwargs):
    """One recipe step writes one run whose outcome is the sandbox's answer, and the
    sandbox is called once with the recipe timeout and the step's arguments."""
    monkeypatch.setattr(settings, "recipe_timeout_seconds", RECIPE_TIMEOUT)
    recorder = SandboxRecorder(**recorder_kwargs)

    with patch("app.services.driver_sandbox.execute_driver_method", side_effect=recorder):
        async with TestSessionLocal() as db:
            result = await _run_recipe_step(
                db,
                HYPERVISOR_ID,
                TEMPLATE,
                "destroy_instance",
                USER_ID,
                redacted(RECIPE_CONTEXT),
                RES_ID,
                "/tmp/recipe-driver",
                RECIPE_CONTEXT,
                {"HERD_password"},
                dedupe_key="instance-1:destroy",
                method_kwargs=METHOD_KWARGS,
            )

    (call,) = recorder.calls
    assert result == call.result
    runs = await read_runs(TestSessionLocal)
    assert [r.action for r in runs] == ["destroy_instance"]
    assert_runs_audit_calls(
        runs, recorder, duration=True, drops_empty_output=frozenset({"destroy_instance"})
    )
    (run,) = runs
    assert (
        run.device_id,
        run.driver_id,
        run.driver_sha256,
        run.user_id,
        run.initiator,
        run.retried_by,
        run.reservation_id,
        run.port_a,
        run.port_b,
        run.dedupe_key,
    ) == (
        HYPERVISOR_ID,
        DRIVER_ID,
        "sha256-recipe",
        USER_ID,
        "dynamic_instance",
        None,
        RES_ID,
        None,
        None,
        "instance-1:destroy",
    )
    assert run.input_params == run_input_params(RECIPE_CONTEXT, METHOD_KWARGS)
    assert_sandbox_call(
        call,
        driver_path="/tmp/recipe-driver",
        action="destroy_instance",
        context=RECIPE_CONTEXT,
        port_a=None,
        port_b=None,
        method_kwargs=METHOD_KWARGS,
        timeout=RECIPE_TIMEOUT,
        dry_run=False,
        driver_metadata=None,
        password_keys={"HERD_password"},
        install_dependencies=True,
    )
    # A recipe step is provisioning, never a counted action (issue #1944, CFG-RUN-11).
    async with TestSessionLocal() as db:
        assert (await db.execute(select(OutboxEvent))).scalars().all() == []


async def _raising_step(db, recorder):
    with patch("app.services.driver_sandbox.execute_driver_method", side_effect=recorder):
        with pytest.raises(SandboxCallRaised):
            await _run_recipe_step(
                db,
                HYPERVISOR_ID,
                TEMPLATE,
                "create_instance",
                USER_ID,
                redacted(RECIPE_CONTEXT),
                RES_ID,
                "/tmp/recipe-driver",
                RECIPE_CONTEXT,
                {"HERD_password"},
            )


async def test_a_recipe_step_whose_sandbox_call_raises_is_recorded_by_class_name(caplog):
    """A recipe step whose sandbox call raises ends its run FAILED with
    `driver raised SandboxCallRaised`, no output, no duration, and its start and end
    times around the call, and the exception still reaches the step's caller (the
    create and teardown paths, whose event handling owns it). The exception's message
    is in no row. One warning carries the message and the traceback, with the class
    name, not the message, in its extra fields."""
    recorder = SandboxRecorder(raises=("create_instance",))

    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        async with TestSessionLocal() as db:
            await _raising_step(db, recorder)

    (call,) = recorder.calls
    runs = await read_runs(TestSessionLocal)
    assert [r.action for r in runs] == ["create_instance"]
    assert_runs_audit_calls(runs, recorder, duration=True)
    (run,) = runs
    assert (run.status, run.error, run.output) == ("FAILED", DRIVER_RAISED_ERROR, None)
    assert utc(run.started_at) <= call.at <= utc(run.completed_at)
    await assert_text_stored_nowhere(TestSessionLocal)

    (log,) = [r for r in caplog.records if getattr(r, "action", None) == "recipe_step_raised"]
    assert (log.driver_action, log.run_id, log.error_class) == (
        "create_instance",
        str(run.id),
        "SandboxCallRaised",
    )
    assert RAISED_MARKER in log.getMessage()
    assert log.exc_info
    assert RAISED_MARKER not in json.dumps(record_extras(log), default=str)


async def test_a_recipe_step_raise_reaches_the_caller_when_its_failed_write_fails(monkeypatch):
    """When the FAILED write for a raised recipe step itself fails, the step's caller
    still gets the sandbox's exception, not the write's."""
    from app.services import execution_service

    async def _write_fails(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(execution_service, "update_execution_run", _write_fails)
    recorder = SandboxRecorder(raises=("create_instance",))

    async with TestSessionLocal() as db:
        await _raising_step(db, recorder)

    assert [c.action for c in recorder.calls] == ["create_instance"]
