"""An execute's `method_kwargs` nests at most 63 levels (CFG-EXEC-18, issue #1915).

`POST /execute` and `POST /execute/internal` hand `method_kwargs` to the driver whole:
the sandbox writes them to an arguments file, whose `json.dump` raises
`RecursionError` past about 990 levels, and the run then ended FAILED with
`execution failed: RecursionError`. A body nested 300 levels answered 201. The field
now takes the one depth bound every stored JSON object takes
(`herd_common.json_depth.refuse_too_deep`, `JSON_OBJECT_MAX_DEPTH`, 63 levels, the
object itself level 1), the bound inventory holds a configuration version's `config`
to (INV-COL-7), which its apply paths forward here as `method_kwargs`: so execution
takes every configuration inventory forwards, and refuses nothing inventory would take.

Unit: the request-body walk (`request_object_fields`) finds exactly one field of the
app that takes a JSON object, and the bound guards it. Functional, through both real
routes: arguments of 63 levels answer 201 and reach the driver whole; 64, 300, and
2000 levels answer the one 422 item `json_too_deep` at `["body", "method_kwargs"]`
before any device read, run row, or driver call, carrying nothing of the value and
leaving no file in the temp directory (`private_temp_root`). A retry of a run stored
before the bound still hands the sandbox what the row holds (CFG-RUN-9); the call's
files are removed then too (CFG-SBX-1, `test_sandbox_temp_files.py`).
"""

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.services import execution_service as ex_service
from herd_common.column_text import nul_text_refusal
from herd_common.json_depth import json_too_deep_refusal, request_object_fields
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
INTERNAL = {"X-Internal-Token": "test-token"}
DEVICE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
# Written at the innermost level of every deep value: no answer may carry it.
MARKER = "depth-marker-7c19"
# The bound as a number, not read from `herd_common.json_depth`, so a change of the
# bound fails here: an object nests at most 63 levels, itself being level 1.
BOUND = 63


def _kwargs(levels: int) -> dict:
    """A `method_kwargs` object `levels` levels deep, itself level 1: one key whose
    value alternates arrays and objects below it, the marker string innermost."""
    value: Any = MARKER
    for level in range(levels, 1, -1):
        value = [value] if level % 2 else {"k": value}
    return {"deep": value}


def test_the_value_builder_nests_exactly_the_levels_asked():
    """`_kwargs(n)` nests n levels: its JSON text opens n brackets before the marker."""
    for levels in (1, 2, BOUND, BOUND + 1, 300):
        text = json.dumps(_kwargs(levels))
        opened = sum(1 for ch in text[: text.index(MARKER)] if ch in "[{")
        assert opened == levels


def test_every_request_object_field_is_guarded_by_the_depth_bound():
    assert request_object_fields(app) == {
        "InternalExecuteRequest.method_kwargs": True,
        "ManualExecuteRequest.method_kwargs": True,
    }


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin", "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


ROUTES = pytest.mark.parametrize(
    ("path", "headers"),
    [("/execute", _admin), ("/execute/internal", lambda: INTERNAL)],
    ids=["execute", "execute-internal"],
)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _run_count() -> int:
    async with TestSessionLocal() as session:
        return (await session.execute(select(func.count()).select_from(ExecutionRun))).scalar_one()


def _mock_pipeline(monkeypatch) -> MagicMock:
    """The device and template reads and the driver load answer at once; the sandbox
    entry is a mock that records what it was handed."""
    device = {
        "id": DEVICE_ID,
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": TEMPLATE_ID,
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        ex_router, "fetch_template", AsyncMock(return_value={"id": TEMPLATE_ID, "sections": []})
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "validate_device_config", lambda *a, **k: None)
    monkeypatch.setattr(ex_service, "validate_device_config_with_schema", lambda *a, **k: None)
    sandbox = MagicMock(return_value={"success": True, "output": None, "duration_ms": 1})
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    return sandbox


def _body(method_kwargs: dict) -> dict:
    return {
        "device_id": DEVICE_ID,
        "user_id": USER_ID,
        "action": "configure",
        "method_kwargs": method_kwargs,
    }


@ROUTES
async def test_arguments_at_the_bound_are_taken_and_reach_the_driver_whole(
    client, monkeypatch, path, headers
):
    sandbox = _mock_pipeline(monkeypatch)

    resp = await client.post(path, json=_body(_kwargs(BOUND)), headers=headers())

    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "SUCCESS"
    assert sandbox.call_count == 1
    assert sandbox.call_args.kwargs["method_kwargs"] == _kwargs(BOUND)
    assert await _run_count() == 1


PAST_BOUND = [BOUND + 1, 300, 2000]


@pytest.mark.parametrize("levels", PAST_BOUND, ids=[str(n) for n in PAST_BOUND])
@ROUTES
async def test_arguments_past_the_bound_are_the_one_422_before_any_device_read_or_run(
    client, monkeypatch, path, headers, levels, private_temp_root
):
    async def _no_read(*args, **kwargs):
        raise AssertionError("a refused execute reads no device and writes no run")

    sandbox = _mock_pipeline(monkeypatch)
    monkeypatch.setattr(ex_router, "fetch_device", _no_read)
    monkeypatch.setattr(ex_router, "run_driver_action", _no_read)

    resp = await client.post(path, json=_body(_kwargs(levels)), headers=headers())

    assert (resp.status_code, resp.json()) == (422, json_too_deep_refusal("body", "method_kwargs"))
    assert resp.json() == {
        "detail": [
            {
                "type": "json_too_deep",
                "loc": ["body", "method_kwargs"],
                "msg": "Value is nested deeper than 63 levels",
            }
        ]
    }
    assert MARKER not in resp.text
    assert sandbox.call_count == 0
    assert await _run_count() == 0
    assert list(private_temp_root.iterdir()) == []


@ROUTES
async def test_a_nul_in_arguments_past_the_bound_is_still_the_nul_refusal(
    client, monkeypatch, path, headers
):
    """The NUL refusal runs first (CFG-EXEC-14), as on inventory's `config`: arguments
    both too deep and holding a NUL answer the NUL item alone."""
    _mock_pipeline(monkeypatch)
    method_kwargs = {**_kwargs(300), "hostname": "a\x00b"}

    resp = await client.post(path, json=_body(method_kwargs), headers=headers())

    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "method_kwargs"))
    assert await _run_count() == 0
