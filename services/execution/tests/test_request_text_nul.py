"""Every request string the execution service takes is classified, each one bound
for a text column refuses a NUL character (issue #1764, CFG-EXEC-14), and each one
written to a `String(n)` column is bounded by `n` (issue #1803, CFG-EXEC-16).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
`CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal; a leaf
written to a column names it (`written_to`), and the check reads the column's length
from the model. PostgreSQL refuses a value longer than a `varchar(n)` (SQLSTATE 22001)
where SQLite stores it, so the proof against the real column is
`test_request_column_bounds_live_pg.py`.
"""

import uuid

import jwt
import pytest
from app.database import Base
from app.main import app
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.schemas.execution import ManualExecuteRequest
from fastapi import HTTPException
from herd_common.column_text import (
    COMPARED_WITH_TEXT,
    FIXED_SET,
    NOT_STORED,
    THROUGH_A_DRIVER,
    classification_problems,
    column_coverage_problems,
    column_length,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
INTERNAL = {"X-Internal-Token": "test-token"}

_EXECUTE_ARGUMENTS = (
    THROUGH_A_DRIVER,
    "execution_runs.input_params (json), stored masked, and the driver's command "
    "lines built from it, execution_command_log.command",
)
CLASSIFICATION = {
    # `POST /execute/internal` takes the same fields, and two that are not text.
    "InternalExecuteRequest.action": written_to(ExecutionRun.action),
    "InternalExecuteRequest.port_a": written_to(ExecutionRun.port_a),
    "InternalExecuteRequest.port_b": written_to(ExecutionRun.port_b),
    "InternalExecuteRequest.method_kwargs": _EXECUTE_ARGUMENTS,
    "ManualExecuteRequest.action": written_to(ExecutionRun.action),
    "ManualExecuteRequest.port_a": written_to(ExecutionRun.port_a),
    "ManualExecuteRequest.port_b": written_to(ExecutionRun.port_b),
    "ManualExecuteRequest.method_kwargs": _EXECUTE_ARGUMENTS,
    "ValidatePackageRequest.package_b64": (NOT_STORED, "decoded and validated in a sandbox"),
    "ValidatePackageRequest.filename": (NOT_STORED, "its suffix picks the archive format"),
    "ValidatePackageRequest.connection_type": (FIXED_SET, "SUPPORTED_CONNECTION_TYPES"),
    "WiringRowSettleRequest.reason": written_to(
        L1ConnectionAssignment.last_error,
        L2PortAssignment.last_error,
        RouteAssignment.last_error,
    ),
    "WiringRowSettleRequest.settle_token": (NOT_STORED, "compared with the row's own token"),
    "WiringPortRef.port": (
        COMPARED_WITH_TEXT,
        "l1_connection_assignments.port_a and port_b, l2_port_assignments.port",
    ),
    "GET /runs query status": (COMPARED_WITH_TEXT, "execution_runs.status"),
    "GET /device-health query last_status": (
        COMPARED_WITH_TEXT,
        "device_health_status.last_status",
    ),
    "GET /drivers/{driver_id}/config-schema query sha256": (
        COMPARED_WITH_TEXT,
        "driver_cache.sha256",
    ),
    "GET /drivers/{driver_id}/config-schema query filename": (
        NOT_STORED,
        "names the archive load_driver extracts",
    ),
    "GET /drivers/{driver_id}/config-schema query connection_type": (
        NOT_STORED,
        "the contract load_driver validates the driver against",
    ),
}


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803).
_STATUS = "a status the service sets"
_PORT_FROM_CANVAS = (
    "a port name of the reservation's fork wiring, sent by cabling and reservations, "
    "never by a request to this service; cabling and inventory hold a port name to "
    "255 characters, the width of this column since issue #1822 "
    "(tests/unit/test_derived_column_widths.py)"
)
COLUMN_EXEMPTIONS = {
    "device_health_status.last_status": _STATUS,
    "device_health_status.poll_tier": "the poll tier the scheduler assigns",
    "driver_cache.local_path": "a path the service builds under its own cache directory",
    "driver_cache.sha256": "the archive's SHA-256 as inventory reports it, 64 hex digits",
    "dynamic_instances.instance_ref": (
        "the handle a hypervisor driver's create returns, taken only when this column "
        "stores it unchanged (`recipe_result.created_instance_ref`, DYN-RESULT-2)"
    ),
    "dynamic_instances.status": _STATUS,
    "execution_command_log.exit_status": (
        "a driver's exit status, made storable in this column by "
        "`driver_sandbox.storable_driver_value` (CFG-EXEC-15)"
    ),
    "execution_runs.dedupe_key": "the NATS event's dedupe key (event_dedupe_key)",
    "execution_runs.driver_sha256": "the driver archive's SHA-256, 64 hex digits",
    "execution_runs.initiator": (
        "a RunInitiator value the service's own writer names; the list's initiator "
        "filters only read it"
    ),
    "execution_runs.status": _STATUS,
    "l1_connection_assignments.intended": _STATUS,
    "l1_connection_assignments.status": _STATUS,
    "l1_connection_assignments.port_a": _PORT_FROM_CANVAS,
    "l1_connection_assignments.port_b": _PORT_FROM_CANVAS,
    "l2_port_assignments.intended": _STATUS,
    "l2_port_assignments.status": _STATUS,
    "l2_port_assignments.port": _PORT_FROM_CANVAS,
    "outbox.subject": "a NATS subject the service names in its own code",
    "route_assignments.intended": _STATUS,
    "route_assignments.status": _STATUS,
    "vlan_assignments.status": _STATUS,
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin", "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


NUL_TEXT = ["\x00", "ge-0/0/1\x00", "\x00configure"]


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize("field", ["action", "port_a", "port_b"])
@pytest.mark.parametrize(
    ("path", "headers"),
    [("/execute", _admin), ("/execute/internal", lambda: INTERNAL)],
    ids=["execute", "execute-internal"],
)
async def test_an_execute_with_a_nul_is_a_422_before_any_run(text, field, path, headers):
    body = {
        "device_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "action": "configure",
        field: text,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(path, json=body, headers=headers())
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("path", "params", "name", "headers"),
    [
        ("/runs", {"status": "{text}"}, "status", _admin),
        ("/device-health", {"last_status": "{text}"}, "last_status", _admin),
        (
            f"/drivers/{uuid.uuid4()}/config-schema",
            {"sha256": "{text}", "filename": "d.zip", "connection_type": "Hypervisor"},
            "sha256",
            lambda: INTERNAL,
        ),
    ],
    ids=["runs-status", "device-health-last_status", "config-schema-sha256"],
)
async def test_a_filter_holding_a_nul_is_a_422_naming_it(text, path, params, name, headers):
    sent = {key: (text if value == "{text}" else value) for key, value in params.items()}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(path, params=sent, headers=headers())
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))


@pytest.mark.parametrize(
    "method_kwargs",
    [
        {"commands": ["hostname a\x00b"]},
        {"hostname": "\x00"},
        {"interfaces": {"eth\x00": {"ip": "192.0.2.1/24"}}},
        {"bgp": [{"neighbors": [{"password": "x\x00"}]}]},
    ],
    ids=["list-string", "value", "nested-key", "deep-value"],
)
@pytest.mark.parametrize(
    ("path", "headers"),
    [("/execute", _admin), ("/execute/internal", lambda: INTERNAL)],
    ids=["execute", "execute-internal"],
)
async def test_method_kwargs_holding_a_nul_anywhere_is_a_422_before_any_run(
    monkeypatch, method_kwargs, path, headers
):
    from app.routers import executions as router

    async def _no_run(*args, **kwargs):
        raise AssertionError("a refused execute reads no device and writes no run")

    monkeypatch.setattr(router, "fetch_device", _no_run)
    monkeypatch.setattr(router, "run_driver_action", _no_run)
    body = {
        "device_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "action": "configure",
        "method_kwargs": method_kwargs,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(path, json=body, headers=headers())
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "method_kwargs"))


# Length bounds (issue #1803, CFG-EXEC-16) -------------------------------------------

_BOUNDED = {
    "action": ExecutionRun.action,
    "port_a": ExecutionRun.port_a,
    "port_b": ExecutionRun.port_b,
}


def _too_long(field: str, length: int) -> dict:
    return {
        "detail": [
            {
                "type": "string_too_long",
                "loc": ["body", field],
                "msg": f"String should have at most {length} characters",
            }
        ]
    }


@pytest.mark.parametrize("field", sorted(_BOUNDED))
def test_a_field_at_its_column_length_passes_and_one_more_is_the_one_item(field):
    length = column_length(_BOUNDED[field])
    base = {"device_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()), "action": "configure"}
    # Characters, not bytes: a varchar(n) holds n characters of any width.
    assert getattr(ManualExecuteRequest(**{**base, field: "\U0001d11e" * length}), field) == (
        "\U0001d11e" * length
    )
    with pytest.raises(ValidationError) as exc:
        ManualExecuteRequest(**{**base, field: "x" * (length + 1)})
    assert exc.value.errors(include_url=False, include_input=False, include_context=False) == [
        {
            "type": "string_too_long",
            "loc": (field,),
            "msg": f"String should have at most {length} characters",
        }
    ]


@pytest.mark.parametrize("field", sorted(_BOUNDED))
@pytest.mark.parametrize(
    ("path", "headers"),
    [("/execute", _admin), ("/execute/internal", lambda: INTERNAL)],
    ids=["execute", "execute-internal"],
)
async def test_an_execute_one_past_a_column_is_a_422_before_any_run(
    monkeypatch, field, path, headers
):
    from app.routers import executions as router

    async def _no_run(*args, **kwargs):
        raise AssertionError("a refused execute reads no device and writes no run")

    monkeypatch.setattr(router, "fetch_device", _no_run)
    monkeypatch.setattr(router, "run_driver_action", _no_run)
    length = column_length(_BOUNDED[field])
    body = {
        "device_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "action": "configure",
        field: "x" * (length + 1),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(path, json=body, headers=headers())
    assert (resp.status_code, resp.json()) == (422, _too_long(field, length))


@pytest.mark.parametrize(
    ("path", "headers"),
    [("/execute", _admin), ("/execute/internal", lambda: INTERNAL)],
    ids=["execute", "execute-internal"],
)
async def test_an_execute_at_each_column_length_reaches_the_run_unchanged(
    monkeypatch, path, headers
):
    from app.routers import executions as router

    seen: dict = {}

    async def _device(device_id):
        return {"id": str(device_id), "template_id": str(uuid.uuid4())}

    async def _template(template_id):
        return {"id": str(template_id)}

    async def _run(db, device, template, action, user_id, **kwargs):
        seen.update(action=action, port_a=kwargs["port_a"], port_b=kwargs["port_b"])
        raise HTTPException(status_code=418, detail="stop before the run")

    monkeypatch.setattr(router, "fetch_device", _device)
    monkeypatch.setattr(router, "fetch_template", _template)
    monkeypatch.setattr(router, "run_driver_action", _run)
    # The internal route takes only `configure`, so the action at its length goes
    # through the admin route alone.
    action = "a" * column_length(ExecutionRun.action) if path == "/execute" else "configure"
    body = {
        "device_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "action": action,
        "port_a": "p" * column_length(ExecutionRun.port_a),
        "port_b": "q" * column_length(ExecutionRun.port_b),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(path, json=body, headers=headers())
    assert resp.status_code == 418, resp.text
    assert seen == {key: body[key] for key in ("action", "port_a", "port_b")}
