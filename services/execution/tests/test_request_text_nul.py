"""Every request string the execution service takes is classified, and each one bound
for a text column refuses a NUL character (issue #1764, CFG-EXEC-14).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
`CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid

import jwt
import pytest
from app.main import app
from herd_common.column_text import (
    FIXED_SET,
    NOT_STORED,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    THROUGH_A_DRIVER,
    classification_problems,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
INTERNAL = {"X-Internal-Token": "test-token"}

CLASSIFICATION = {
    "ManualExecuteRequest.action": (TEXT_COLUMN, "execution_runs.action"),
    "ManualExecuteRequest.port_a": (TEXT_COLUMN, "execution_runs.port_a"),
    "ManualExecuteRequest.port_b": (TEXT_COLUMN, "execution_runs.port_b"),
    "ManualExecuteRequest.method_kwargs": (
        THROUGH_A_DRIVER,
        "execution_runs.input_params (json), stored masked, and the driver's command "
        "lines built from it, execution_command_log.command",
    ),
    "ValidatePackageRequest.package_b64": (NOT_STORED, "decoded and validated in a sandbox"),
    "ValidatePackageRequest.filename": (NOT_STORED, "its suffix picks the archive format"),
    "ValidatePackageRequest.connection_type": (FIXED_SET, "SUPPORTED_CONNECTION_TYPES"),
    "GET /runs query status": (TEXT_COLUMN, "compared with execution_runs.status"),
    "GET /device-health query last_status": (
        TEXT_COLUMN,
        "compared with device_health_status.last_status",
    ),
    "GET /drivers/{driver_id}/config-schema query sha256": (
        TEXT_COLUMN,
        "compared with driver_cache.sha256",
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


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin", "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


NUL_TEXT = ["\x00", "ge-0/0/1\x00", "\x00configure"]


def _nul_items(resp) -> list[tuple]:
    assert resp.status_code == 422, resp.text
    return [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]]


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
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", field], NUL_TEXT_MESSAGE)]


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
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["query", name], NUL_TEXT_MESSAGE)]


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
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", "method_kwargs"], NUL_TEXT_MESSAGE)]
