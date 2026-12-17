"""Edge-branch coverage for execution_service.py.

Covers:
- insert_command_log when every row lacks a command (returns 0, line 124).
- list_execution_runs created_after / created_before filters (lines 160, 162).
- run_driver_action DryRunRefused path (lines 368-380): a refused dry-run is
  recorded as a FAILED run, not propagated.
- run_driver_action command-log persistence failure (lines 385-388): a failing
  insert_command_log is logged and swallowed; the run still succeeds.
- run_driver_action driver-result gating (issue #370): a returned
  {"success": False} records FAILED with the output preserved; a bare-data
  output without a success key stays SUCCESS.
- status_output_says_unreachable (issues #1694, #1702): the one reading of an
  unreachable `status` answer, on its whole truth table.
- run_driver_action "Starting driver execution" log line (issue #872
  follow-up): method_kwargs values never reach the log, only the key names.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.services import execution_service as ex_service
from app.services.driver_loader import DriverPackageError
from app.services.driver_sandbox import DryRunRefused
from app.services.execution_service import (
    insert_command_log,
    list_execution_runs,
    run_driver_action,
    status_output_says_unreachable,
)
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import (
    RUN_RAISED_ERROR,
    SECRET_VALUE,
    TEMPLATE_WITH_SECRET,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    assert_text_stored_nowhere,
    read_runs,
    record_extras,
    run_input_params,
    utc,
)
from tests._status_unreachable_cases import CASES

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

DEVICE_ID = uuid.uuid4()
DRIVER_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with TestSessionLocal() as session:
        yield session


def _device_data() -> dict:
    return {
        "id": str(DEVICE_ID),
        "driver_id": str(DRIVER_ID),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "field_data": {},
        "name": "dev",
    }


def _template_data() -> dict:
    return {"sections": []}


# --- insert_command_log: all rows skipped (line 124) ---


@pytest.mark.asyncio
async def test_insert_command_log_all_rows_without_command_returns_zero(db):
    run = ExecutionRun(
        device_id=DEVICE_ID,
        driver_id=DRIVER_ID,
        driver_sha256="sha",
        action="status",
        user_id=USER_ID,
        status="SUCCESS",
        input_params={},
        initiator="user",
    )
    db.add(run)
    await db.commit()

    # Every row lacks a "command" key, so all are skipped and the count is 0.
    rows = [{"response": "x"}, {"command": ""}, {"duration_ms": 5}]
    count = await insert_command_log(db, run.id, rows)
    assert count == 0


# --- list_execution_runs date filters (lines 160, 162) ---


@pytest.mark.asyncio
async def test_list_execution_runs_created_after_and_before(db):
    base = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    for offset_days in (0, 5, 10):
        run = ExecutionRun(
            device_id=DEVICE_ID,
            driver_id=DRIVER_ID,
            driver_sha256="sha",
            action="status",
            user_id=USER_ID,
            status="SUCCESS",
            input_params={},
            created_at=base + timedelta(days=offset_days),
            initiator="user",
        )
        db.add(run)
    await db.commit()

    # created_after keeps the day-5 and day-10 runs.
    items, total = await list_execution_runs(db, created_after=base + timedelta(days=1))
    assert total == 2

    # created_before keeps the day-0 run only (strict <).
    items, total = await list_execution_runs(db, created_before=base + timedelta(days=1))
    assert total == 1

    # A window that brackets only the day-5 run.
    items, total = await list_execution_runs(
        db,
        created_after=base + timedelta(days=1),
        created_before=base + timedelta(days=8),
    )
    assert total == 1

    # device_id and status filters narrow the result set too.
    items, total = await list_execution_runs(db, device_id=DEVICE_ID)
    assert total == 3
    items, total = await list_execution_runs(db, device_id=uuid.uuid4())
    assert total == 0
    items, total = await list_execution_runs(db, status_filter="SUCCESS")
    assert total == 3
    items, total = await list_execution_runs(db, status_filter="FAILED")
    assert total == 0


# --- run_driver_action broken driver package (issue #279) ---


@pytest.mark.asyncio
async def test_run_driver_action_driver_package_error_records_failed(db, monkeypatch):
    """A structurally broken package on the manual-execute path is a FAILED run.

    load_driver raises DriverPackageError for validation failures since issue
    #279 (previously ValueError), so this handler must catch it: an escape here
    would turn a broken package into a 500 instead of a recorded FAILED run.
    """
    monkeypatch.setattr(
        ex_service,
        "load_driver",
        AsyncMock(side_effect=DriverPackageError("Driver validation failed: no Driver class")),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    # The row stores only a fixed, HERD-authored class-name string (issue
    # #840, extended to driver-load failures): the DriverPackageError's own
    # message never reaches the row.
    assert run.error == "driver load failed: DriverPackageError"


# --- run_driver_action DryRunRefused (lines 368-380) ---


@pytest.mark.asyncio
async def test_run_driver_action_dry_run_refused_records_failed(db, monkeypatch):
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))

    def _refuse(**kwargs):
        raise DryRunRefused("driver does not advertise dry-run support")

    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_refuse))

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, dry_run=True, initiator="user"
    )
    assert run.status == "FAILED"
    assert "dry-run refused" in run.error


# --- run_driver_action command-log persistence failure (lines 385-388) ---


@pytest.mark.asyncio
async def test_run_driver_action_command_log_failure_swallowed(db, monkeypatch):
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": True,
                "output": {"ok": True},
                "duration_ms": 7,
                "transcript": [{"command": "show version"}],
            }
        ),
    )
    # The transcript persist raises; run_driver_action must swallow it and the
    # run must still be SUCCESS.
    monkeypatch.setattr(
        ex_service,
        "insert_command_log",
        AsyncMock(side_effect=RuntimeError("insert failed")),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "SUCCESS"
    assert run.duration_ms == 7


# --- run_driver_action driver-result gating (issue #370) ---


@pytest.mark.asyncio
async def test_run_driver_action_driver_result_failure_records_failed(db, monkeypatch):
    """A driver that RETURNS {'success': False} is a FAILED run, not SUCCESS.

    The sandbox transport flag only says the subprocess did not raise; before
    issue #370 this path recorded SUCCESS with the failure buried in output.
    The full output payload must survive on the FAILED row.
    """
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": True,
                "output": {"success": False, "error": "mock injected failure on connect_ports"},
                "duration_ms": 5,
            }
        ),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    assert run.error == "mock injected failure on connect_ports"
    assert run.output is not None
    assert "mock injected failure on connect_ports" in run.output
    assert run.duration_ms == 5


@pytest.mark.asyncio
async def test_run_driver_action_driver_result_failure_without_error_message(db, monkeypatch):
    """A result-level failure with no error string gets the fallback wording."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(return_value={"success": True, "output": {"success": False}, "duration_ms": 3}),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    assert run.error == "driver reported failure"


@pytest.mark.asyncio
async def test_run_driver_action_bare_data_output_stays_success(db, monkeypatch):
    """An output dict with no success key is a bare-data return and stays SUCCESS.

    Conservative posture (issue #370): only an explicit success: False fails the
    run, so drivers returning plain data (frr_mgmt transcripts, status metrics)
    are unaffected by the gate.
    """
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": True,
                "output": {"uptime_seconds": 4242, "status": "ok"},
                "duration_ms": 4,
            }
        ),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "SUCCESS"
    assert run.error is None


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_status_output_says_unreachable_table(case):
    """The one predicate for an unreachable `status` answer, on its whole table.

    The health poll (OPS-POLL-7) and the device check (OPS-HEALTH-9) both read
    a `status` run through this function (issue #1702); the table lives in
    tests/_status_unreachable_cases.py so the device-check tests drive the same
    rows through the API.
    """
    assert status_output_says_unreachable(case.stored) is case.unreachable


@pytest.mark.asyncio
@pytest.mark.parametrize("falsy_success", [0, ""])
async def test_run_driver_action_falsy_success_value_records_failed(db, monkeypatch, falsy_success):
    """A PRESENT success key is judged falsy, not identity-False.

    The sandbox boundary is JSON, so a driver violating the bool contract with
    {"success": 0} or {"success": ""} still crosses as a falsy non-False value;
    the gate must fail these rather than record SUCCESS (review finding on
    issue #370). The bare-data posture is untouched: only a present key fails.
    """
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": True,
                "output": {"success": falsy_success},
                "duration_ms": 2,
            }
        ),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    assert run.error == "driver reported failure"


# --- run_driver_action raised-exception handling (issue #840) ---
#
# A driver call that RAISED (sandbox transport failure, result["success"] is
# False, with exception_class/exception_message set by driver_sandbox.py) must
# never store or return the raw exception text: only the class name. This is
# distinct from a driver that RETURNS {"success": False}, covered above,
# which keeps the driver's own message verbatim.


@pytest.mark.asyncio
async def test_run_driver_action_raised_exception_stores_class_name_only(db, monkeypatch):
    """error is 'driver raised <Class>'; the secret-looking message text
    appears nowhere in the stored run.error or in run.output."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": False,
                "output": None,
                "error": "driver raised AttributeError",
                "exception_class": "AttributeError",
                "exception_message": (
                    "'Driver' object has no attribute 'configure' at host "
                    "10.9.9.9 with token sekrit-token-value"
                ),
                "duration_ms": 4,
            }
        ),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    assert run.error == "driver raised AttributeError"
    # The secret-looking substring must not leak into anything persisted.
    assert "sekrit-token-value" not in (run.error or "")
    assert "10.9.9.9" not in (run.error or "")
    assert run.output is None


@pytest.mark.asyncio
async def test_run_driver_action_raised_exception_logs_full_text_with_run_id(
    db, monkeypatch, caplog
):
    """The full exception text goes to the service log, tagged with run_id,
    even though it never reaches the stored/returned error."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": False,
                "output": None,
                "error": "driver raised RuntimeError",
                "exception_class": "RuntimeError",
                "exception_message": "connection refused to 10.9.9.9",
                "duration_ms": 4,
            }
        ),
    )

    with caplog.at_level("ERROR"):
        run = await run_driver_action(
            db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
        )

    assert run.status == "FAILED"
    matching = [r for r in caplog.records if getattr(r, "run_id", None) == str(run.id)]
    assert len(matching) == 1
    assert matching[0].exception_class == "RuntimeError"
    assert matching[0].exception_message == "connection refused to 10.9.9.9"

    # What an operator actually reads is the line herd_common's JSONFormatter
    # emits, and that formatter keeps only a fixed allowlist of extra keys, so
    # the asserts above would pass even if the diagnosis never reached the
    # container log. Format the record for real and check the text survived.
    from herd_common.logging import JSONFormatter

    line = JSONFormatter("execution").format(matching[0])
    assert "connection refused to 10.9.9.9" in line
    assert "RuntimeError" in line
    assert str(run.id) in line


@pytest.mark.asyncio
async def test_run_driver_action_returned_failure_keeps_driver_message(db, monkeypatch):
    """A driver that RAISES no exception but RETURNS a failure keeps its own
    message verbatim; this is the pre-existing rule #370 path, unaffected by
    the raised-exception handling above."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "execute_driver_method",
        MagicMock(
            return_value={
                "success": True,
                "output": {"success": False, "error": "vtysh: command rejected"},
                "duration_ms": 6,
            }
        ),
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )
    assert run.status == "FAILED"
    assert run.error == "vtysh: command rejected"


# --- run_driver_action configure validation: published schema vs registry ---


# The FRR Management driver's published schema, read from the driver as shipped
# (issue #1457: a hand copy here had lost its length and count bounds). It
# accepts raw vtysh lines under `commands`, which the neutral registry Management
# schema (additionalProperties:False over {vlan,ip,hostname,description}) would
# reject.
def _frr_published_schema() -> dict:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "drivers" / "frr_mgmt" / "driver.py"
    spec = importlib.util.spec_from_file_location("frr_mgmt_schema_for_edges", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Driver.config_schema()


_FRR_PUBLISHED_SCHEMA = _frr_published_schema()


def _ok_method(**kwargs):
    return MagicMock(return_value={"success": True, "output": None, "duration_ms": 1})()


@pytest.mark.asyncio
async def test_configure_accepts_commands_when_driver_publishes_schema(db, monkeypatch):
    """The blocker fix: with a published schema allowing `commands`, a configure
    call carrying raw vtysh lines passes validation and the run succeeds, where
    the registry-only path would have rejected it as an additional property."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "get_driver_config_schema",
        AsyncMock(return_value=_FRR_PUBLISHED_SCHEMA),
    )
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    run = await run_driver_action(
        db,
        _device_data(),
        _template_data(),
        "configure",
        USER_ID,
        method_kwargs={"commands": ["ip route 192.0.2.0/24 blackhole"]},
        initiator="user",
    )
    assert run.status == "SUCCESS"


@pytest.mark.asyncio
async def test_run_driver_action_start_log_omits_method_kwargs_values(db, monkeypatch, caplog):
    """Issue #872 follow-up: the "Starting driver execution" log line used to
    pass the raw method_kwargs dict through `extra`. The old fixed-allowlist
    JSONFormatter silently dropped it, but once that formatter started
    emitting every extra, the raw dict became a leak: for a "configure"
    action, method_kwargs IS the device config, and a free-text line inside
    it (a "username ... secret ..." vtysh command, an SNMP community) can
    carry a credential that no key-name redaction rule catches, because the
    secret material lives inside a VALUE, not under a credential-shaped key.
    Only the key names may reach the log; the raw values must not."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service,
        "get_driver_config_schema",
        AsyncMock(return_value=_FRR_PUBLISHED_SCHEMA),
    )
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    secret_value = "S3cr3t-Do-Not-Leak-71fa"
    method_kwargs = {"commands": [f"username admin secret {secret_value}"]}

    with caplog.at_level("INFO"):
        run = await run_driver_action(
            db,
            _device_data(),
            _template_data(),
            "configure",
            USER_ID,
            method_kwargs=method_kwargs,
            initiator="user",
        )
    assert run.status == "SUCCESS"

    matching = [r for r in caplog.records if r.getMessage() == "Starting driver execution"]
    assert len(matching) == 1

    from herd_common.logging import JSONFormatter

    line = JSONFormatter("execution").format(matching[0])
    assert secret_value not in line
    output = json.loads(line)
    assert output.get("method_kwarg_keys") == ["commands"]
    assert "method_kwargs" not in output


@pytest.mark.asyncio
async def test_configure_registry_fallback_when_no_published_schema(db, monkeypatch):
    """No published schema => byte-for-byte registry behavior. The registry
    Management schema accepts `hostname` but rejects `commands` with a 422."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    # hostname is in the registry Management schema, so this passes.
    ok = await run_driver_action(
        db,
        _device_data(),
        _template_data(),
        "configure",
        USER_ID,
        method_kwargs={"hostname": "mgmt"},
        initiator="user",
    )
    assert ok.status == "SUCCESS"

    # commands is not in the registry schema, so this is rejected with a 422 and
    # the run is recorded FAILED.
    with pytest.raises(HTTPException) as exc:
        await run_driver_action(
            db,
            _device_data(),
            _template_data(),
            "configure",
            USER_ID,
            method_kwargs={"commands": ["ip route 192.0.2.0/24 blackhole"]},
            initiator="user",
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_configure_unsafe_published_schema_falls_back_to_registry(db, monkeypatch, caplog):
    """A hostile/malformed published schema must never break or bypass
    validation: a non-local $ref raises PublishedSchemaError, the caller falls
    back to the registry. Registry-valid kwargs then pass; registry-invalid
    kwargs are rejected (the published schema cannot smuggle `commands` through).
    The fallback's log line carries the error's class in `extra` and the error's
    fixed text in the message; nothing the driver wrote reaches either (issue #1923)."""
    hostile_schema = {
        "type": "object",
        "properties": {"x": {"$ref": "http://169.254.169.254/latest/meta-data/"}},
    }
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        ex_service, "get_driver_config_schema", AsyncMock(return_value=hostile_schema)
    )
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    # Fell back to registry, which accepts hostname.
    with caplog.at_level("WARNING"):
        ok = await run_driver_action(
            db,
            _device_data(),
            _template_data(),
            "configure",
            USER_ID,
            method_kwargs={"hostname": "mgmt"},
            initiator="user",
        )
    assert ok.status == "SUCCESS"
    (record,) = [
        r for r in caplog.records if r.getMessage().startswith("Driver-published schema unusable")
    ]
    assert record.error_class == "PublishedSchemaError"
    assert "169.254.169.254" not in json.dumps(record_extras(record), default=str)
    assert record.getMessage() == (
        "Driver-published schema unusable (PublishedSchemaError); falling back to registry: "
        "published schema uses a non-local $ref; remote references are forbidden"
    )

    # Fell back to registry, which rejects commands: the hostile schema did not
    # widen the vocabulary.
    with pytest.raises(HTTPException) as exc:
        await run_driver_action(
            db,
            _device_data(),
            _template_data(),
            "configure",
            USER_ID,
            method_kwargs={"commands": ["ip route 192.0.2.0/24 blackhole"]},
            initiator="user",
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_configure_validation_runs_after_load_driver(db, monkeypatch):
    """Ordering guard: the published-schema lookup is only correct after
    load_driver has populated the cache for the current SHA. Lock in that
    load_driver is awaited before get_driver_config_schema is read, so a future
    refactor cannot move validation back above the load (which would see a cold
    cache and silently fall back to the registry)."""
    calls = []
    monkeypatch.setattr(
        ex_service,
        "load_driver",
        AsyncMock(side_effect=lambda *a, **k: calls.append("load") or "/tmp/driver"),
    )
    monkeypatch.setattr(
        ex_service,
        "get_driver_config_schema",
        AsyncMock(side_effect=lambda *a, **k: calls.append("schema") or _FRR_PUBLISHED_SCHEMA),
    )
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    await run_driver_action(
        db,
        _device_data(),
        _template_data(),
        "configure",
        USER_ID,
        method_kwargs={"commands": ["ip route 192.0.2.0/24 blackhole"]},
        initiator="user",
    )
    assert calls.index("load") < calls.index("schema")


@pytest.mark.asyncio
async def test_run_driver_action_start_log_emits_context_keys_not_values(db, monkeypatch, caplog):
    """Issue #905: the start log used to pass the whole redacted context as an
    extra. Redaction masks only template fields typed password, so a text-typed
    secret under a neutral key (an enable password stored as "notes") reached
    the JSON log. Only the sorted key names may be logged."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "execute_driver_method", MagicMock(side_effect=_ok_method))

    secret_value = "Enable-Pw-Do-Not-Leak-93bc"
    device = _device_data()
    device["field_data"] = {"notes": secret_value, "tacacs_key": secret_value}
    template = {
        "sections": [
            {
                "name": "General",
                "fields": [
                    {"key": "notes", "type": "string"},
                    {"key": "tacacs_key", "type": "string"},
                ],
            }
        ]
    }

    with caplog.at_level("INFO"):
        run = await run_driver_action(db, device, template, "status", USER_ID, initiator="user")
    assert run.status == "SUCCESS"

    matching = [r for r in caplog.records if r.getMessage() == "Starting driver execution"]
    assert len(matching) == 1

    from herd_common.logging import JSONFormatter

    line = JSONFormatter("execution").format(matching[0])
    assert secret_value not in line
    output = json.loads(line)
    assert "context" not in output
    keys = output["context_keys"]
    assert keys == sorted(keys)
    assert "HERD_notes" in keys
    assert "HERD_tacacs_key" in keys


# --- An unexpected exception after the row is written (issue #1097) ---


async def _reread(run_id):
    async with TestSessionLocal() as session:
        return await session.get(ExecutionRun, run_id)


@pytest.mark.asyncio
async def test_run_driver_action_unexpected_load_error_records_failed(db, monkeypatch, caplog):
    """A load error outside DriverPackageError, ValueError, and RuntimeError (an
    IntegrityError from the cache write, before #1097's upsert) used to escape with
    the run left PENDING for good. It now ends FAILED with a class-name-only error,
    and the exception text reaches the log message only."""
    from sqlalchemy.exc import IntegrityError

    monkeypatch.setattr(
        ex_service,
        "load_driver",
        AsyncMock(
            side_effect=IntegrityError(
                "INSERT INTO driver_cache /secret/path", {}, Exception("UNIQUE failed")
            )
        ),
    )
    with caplog.at_level("ERROR"):
        run = await run_driver_action(
            db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
        )

    assert run.status == "FAILED"
    assert run.error == "execution failed: IntegrityError"
    assert run.completed_at is not None
    stored = await _reread(run.id)
    assert stored.status == "FAILED"
    assert "/secret/path" not in stored.error
    assert any("/secret/path" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_run_driver_action_unexpected_sandbox_error_records_failed(db, monkeypatch):
    """An exception raised while the run is RUNNING ends it FAILED, not RUNNING."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ex_service, "execute_driver_method", MagicMock(side_effect=OSError("fork failed"))
    )

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )

    assert run.status == "FAILED"
    assert run.error == "execution failed: OSError"
    assert (await _reread(run.id)).status == "FAILED"


@pytest.mark.asyncio
async def test_fail_run_unexpected_keeps_a_final_status(db):
    """The FAILED write is a compare-and-swap on PENDING or RUNNING: a run that
    already reached a final status keeps it."""
    run = ExecutionRun(
        device_id=DEVICE_ID,
        driver_id=DRIVER_ID,
        driver_sha256="sha",
        action="status",
        user_id=USER_ID,
        status="SUCCESS",
        input_params={},
        initiator="user",
    )
    db.add(run)
    await db.commit()

    result = await ex_service._fail_run_unexpected(db, run.id, RuntimeError("late"))
    assert result.status == "SUCCESS"
    assert result.error is None


@pytest.mark.asyncio
async def test_fail_run_unexpected_reraises_original_when_the_write_fails(db, monkeypatch):
    original = KeyError("boom")
    monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(KeyError) as exc:
        await ex_service._fail_run_unexpected(db, uuid.uuid4(), original)
    assert exc.value is original


# --- A manual run's row is the sandbox's answer, and the call is exact ---------
#
# CFG-RUNSTATE-3 and CFG-RUNSTATE-4: the row goes RUNNING with started_at before the
# sandbox call and ends with the sandbox's status, output, error, completed_at, and
# duration_ms. The sandbox receives the loaded driver path, the unredacted context,
# the ports, the arguments, the dry-run flag, the driver's cached metadata, and the
# template's password keys (CFG-SBX-2, CFG-DRY-1).

RES_ID = uuid.uuid4()
# A distinct metadata dict, so a call that does not pass the cached metadata is seen.
DRIVER_METADATA = {"supports_dry_run": False, "supports_vrf": False, "marker": "cached"}


def _secret_device_data() -> dict:
    return {**_device_data(), "field_data": {"ip": "10.0.0.9", "password": SECRET_VALUE}}


# The context the driver must receive, written out.
MANUAL_CONTEXT = {
    "HERD_ip": "10.0.0.9",
    "HERD_password": SECRET_VALUE,
    "HERD_device_id": str(DEVICE_ID),
    "HERD_device_name": "dev",
    "HERD_connection_type": "Management",
    "HERD_reservation_id": str(RES_ID),
    "HERD_user_id": str(USER_ID),
}


def _drive_with(monkeypatch, execute_fn):
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver-x"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value=DRIVER_METADATA))
    monkeypatch.setattr(ex_service, "execute_driver_method", execute_fn)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recorder_kwargs",
    [{}, {"empty_output": True}, {"fail": ("connect_ports",)}, {"raises": ("connect_ports",)}],
    ids=["succeeds", "succeeds_empty_output", "fails", "raises"],
)
async def test_manual_run_row_is_the_sandbox_answer_and_the_call_is_exact(
    db, monkeypatch, recorder_kwargs
):
    """One manual run, called without a dry_run argument: one row whose status,
    output (none for an empty one), error, duration, and timestamps are the sandbox's
    answer, with the redacted context and the arguments stored and dry_run recorded
    False; the sandbox is called once with exactly the keywords the run passes: the
    ports, the arguments, dry_run False, the cached metadata, and the password keys,
    with no timeout of its own and the sandbox's own dependency install left on. A
    sandbox call that raises ends the run FAILED with `execution failed:
    SandboxCallRaised` and no duration, and no row holds the exception's message. The
    arguments use only the port action's contract keys (CFG-EXEC-20)."""
    recorder = SandboxRecorder(**recorder_kwargs)
    _drive_with(monkeypatch, recorder)

    returned = await run_driver_action(
        db,
        _secret_device_data(),
        TEMPLATE_WITH_SECRET,
        "connect_ports",
        USER_ID,
        reservation_id=RES_ID,
        port_a="1/1",
        port_b="1/2",
        method_kwargs={"tag": "10g"},
        initiator="user",
    )

    runs = await read_runs(TestSessionLocal)
    assert [r.id for r in runs] == [returned.id]
    assert_runs_audit_calls(
        runs,
        recorder,
        duration=True,
        drops_empty_output=frozenset({"connect_ports"}),
        raised_error=RUN_RAISED_ERROR,
    )
    await assert_text_stored_nowhere(TestSessionLocal)
    (run,) = runs
    assert (run.user_id, run.reservation_id, run.port_a, run.port_b) == (
        USER_ID,
        RES_ID,
        "1/1",
        "1/2",
    )
    assert run.input_params == run_input_params(MANUAL_CONTEXT, {"tag": "10g"})
    (call,) = recorder.calls
    assert_sandbox_call(
        call,
        driver_path="/tmp/driver-x",
        action="connect_ports",
        context=MANUAL_CONTEXT,
        port_a="1/1",
        port_b="1/2",
        method_kwargs={"tag": "10g"},
        timeout=None,
        dry_run=False,
        driver_metadata=DRIVER_METADATA,
        password_keys={"HERD_password"},
        install_dependencies=True,
    )


@pytest.mark.asyncio
async def test_dry_run_refused_run_carries_both_timestamps(db, monkeypatch):
    """CFG-RUNSTATE-3: a dry run the sandbox refuses ends FAILED with
    `dry-run refused: <reason>`, its started_at taken before the sandbox call and its
    completed_at after it."""
    entered = []

    def _refuse(**kwargs):
        entered.append(datetime.now(timezone.utc))
        raise DryRunRefused("driver does not advertise dry-run support")

    _drive_with(monkeypatch, _refuse)
    await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, dry_run=True, initiator="user"
    )

    (run,) = await read_runs(TestSessionLocal)
    assert (run.status, run.output, run.error) == (
        "FAILED",
        None,
        "dry-run refused: driver does not advertise dry-run support",
    )
    assert utc(run.started_at) <= entered[0] <= utc(run.completed_at)


@pytest.mark.asyncio
async def test_manual_run_stores_the_transcript_rows_with_their_exit_status(db, monkeypatch):
    """CFG-TX-3 through run_driver_action: the transcript the sandbox returns is
    stored, rows without a command skipped and the rest numbered from 1 in order,
    each keeping its exit_status (`ok` when empty) cut to exactly 20 characters."""
    transcript = [
        {"command": "show version", "response": "v1", "duration_ms": 3, "exit_status": "error"},
        {"response": "a row with no command"},
        {"command": "show ports", "exit_status": ""},
        {"command": "show long", "exit_status": "x" * 19 + "yz"},
        {"command": "show twenty", "exit_status": "t" * 20},
    ]
    _drive_with(monkeypatch, SandboxRecorder(transcript=transcript))

    run = await run_driver_action(
        db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
    )

    rows = await ex_service.list_command_log(db, run.id)
    assert [(r.seq, r.command, r.response, r.exit_status) for r in rows] == [
        (1, "show version", "v1", "error"),
        (2, "show ports", None, "ok"),
        (3, "show long", None, "x" * 19 + "y"),
        (4, "show twenty", None, "t" * 20),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [True, False], ids=["wrapped_cause", "no_cause"])
async def test_driver_load_failure_log_names_the_cause_class(db, monkeypatch, caplog, wrapped):
    """CFG-EXEC-9: the load-failure log line names the wrapped cause's class when the
    error wraps one, else the error's own class; the row holds the fixed text."""

    async def _load(*args, **kwargs):
        if wrapped:
            try:
                raise ConnectionRefusedError("refused by 10.9.9.9")
            except ConnectionRefusedError as cause:
                raise DriverPackageError("download failed") from cause
        raise DriverPackageError("no Driver class")

    monkeypatch.setattr(ex_service, "load_driver", _load)
    with caplog.at_level("ERROR"):
        run = await run_driver_action(
            db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
        )

    expected = "ConnectionRefusedError" if wrapped else "DriverPackageError"
    assert (run.status, run.error) == ("FAILED", f"driver load failed: {expected}")
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(f"Driver load failed on run {run.id} ")
    ]
    assert len(lines) == 1
    assert lines[0].startswith(f"Driver load failed on run {run.id} ({expected}): ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "published_schema",
    [None, {"type": "object", "properties": {"x": {"$ref": "http://169.254.169.254/"}}}],
    ids=["no_published_schema", "unusable_published_schema"],
)
async def test_configure_refusal_names_the_device_on_both_validation_paths(
    db, monkeypatch, published_schema
):
    """CFG-EXEC-10: a refused configure input names the device in its prefix, whether
    the registry judged it directly (no published schema) or as the fallback for an
    unusable one; the stored error is the answered text."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(
        ex_service, "get_driver_config_schema", AsyncMock(return_value=published_schema)
    )
    monkeypatch.setattr(ex_service, "execute_driver_method", SandboxRecorder())

    with pytest.raises(HTTPException) as exc:
        await run_driver_action(
            db,
            _device_data(),
            _template_data(),
            "configure",
            USER_ID,
            method_kwargs={"commands": ["ip route 192.0.2.0/24 blackhole"]},
            initiator="user",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail.startswith("device 'dev': ")
    (run,) = await read_runs(TestSessionLocal)
    assert (run.status, run.error) == ("FAILED", exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True], ids=["unstructured", "raised"])
async def test_child_failure_stderr_is_logged_only_without_a_structured_line(
    db, monkeypatch, caplog, structured
):
    """Issue #840: a child that failed without a structured exception line has its
    stderr logged in one line with the run id; a child whose driver call raised is
    logged through the exception line instead, and its stderr is not logged."""
    result = {
        "success": False,
        "output": None,
        "error": "driver process failed",
        "stderr": "Traceback: stderr-marker-61",
        "duration_ms": 2,
    }
    if structured:
        result.update(exception_class="RuntimeError", exception_message="boom")
    _drive_with(monkeypatch, MagicMock(return_value=result))

    with caplog.at_level("ERROR"):
        run = await run_driver_action(
            db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
        )

    lines = [r.getMessage() for r in caplog.records if "stderr-marker-61" in r.getMessage()]
    if structured:
        assert lines == []
    else:
        assert lines == [
            f"Driver process failed on run {run.id} (driver process failed): "
            "Traceback: stderr-marker-61"
        ]
    assert (run.status, run.error) == ("FAILED", "driver process failed")


@pytest.mark.asyncio
async def test_fail_run_unexpected_reraises_original_when_the_run_is_gone(db):
    """CFG-RUNSTATE-5: when the row no longer exists after the write, the original
    exception is raised rather than an empty answer returned."""
    original = KeyError("boom")
    with pytest.raises(KeyError) as exc:
        await ex_service._fail_run_unexpected(db, uuid.uuid4(), original)
    assert exc.value is original
