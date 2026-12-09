"""A run stored with an `input_params` nested past the depth bound is answered, never a
500 (CFG-RUN-9, issue #1861).

Only a run stored before its arguments were masked (CFG-EXEC-8) can hold one: the
masked copy is cut at 32 levels, and the context copies a device's `field_data`, which
inventory bounds at 63 (INV-COL-7). pydantic serializes an `input_params` nested 255
levels and refuses 256, so before this rule `GET /runs` and `GET /runs/{run_id}`
answered 500 for such a row, the list for every run on its page.

Functional, through the real routes, on a row seeded through the session: the detail
and the list answer the run without the top-level keys that nest past
`JSON_OBJECT_MAX_DEPTH` (63), every other key as stored, `input_params_withheld` true, and
one warning naming the run by id, carrying nothing of the value; a shallow run beside
it in the list, `total`, and paging are unaffected; the row is not changed. Seeded one
past the bound (64), at the serializer's edge (255 and 256), at 300, and at 2000, past
the interpreter's recursion limit; a row at the bound (63) is answered whole with no
warning. The answers of an execute, an internal execute, and a retry carry the flag
false, and a retry of a run answered withheld pushes the arguments the row stores,
never the answered ones.

The Postgres side (the real `json` column) is in
`test_driver_text_nul_live_pg.py`.
"""

import json
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token, get_current_user_payload, require_admin
from app.services import execution_service as ex_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
DEVICE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
# Written at the innermost level of every deep value: no answer and no log line may
# carry it.
MARKER = "depth-marker-5e2a"
ACTION = "run_input_params_withheld"
# The bound as a number, not read from `herd_common.json_depth`, so a change of the
# bound fails here: an object nests at most 63 levels, itself being level 1.
BOUND = 63


def _nested(levels: int) -> Any:
    """A JSON value `levels` levels deep (the value itself is level 1, the marker
    string adds none), objects and arrays alternating from an object."""
    value: Any = MARKER
    for level in range(levels, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return value


# A key whose value nests exactly to the bound inside the stored object: kept.
AT_BOUND_KEY = {"edge": json.loads(json.dumps(_nested(BOUND - 1)).replace(MARKER, "kept"))}
SHALLOW = {"HERD_name": "r1", "dry_run": False, **AT_BOUND_KEY}


def _stored(levels: int) -> dict:
    """An input_params nesting `levels` levels: the shallow keys and a `deep` key."""
    return {**SHALLOW, "method_kwargs": _nested(levels - 1)}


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
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    app.dependency_overrides[require_admin] = lambda: ADMIN
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed(input_params: dict, status: str = "SUCCESS") -> str:
    async with TestSessionLocal() as session:
        run = ExecutionRun(
            device_id=uuid.UUID(DEVICE_ID),
            driver_id=uuid.UUID(DRIVER_ID),
            driver_sha256="sha",
            action="configure",
            status=status,
            user_id=uuid.UUID(USER_ID),
            input_params=input_params,
        )
        session.add(run)
        await session.commit()
        return str(run.id)


async def _stored_params(run_id: str) -> Any:
    async with TestSessionLocal() as session:
        return (await session.get(ExecutionRun, uuid.UUID(run_id))).input_params


def _warnings(caplog) -> list[tuple]:
    return [
        (r.levelno, r.run_id, r.getMessage())
        for r in caplog.records
        if getattr(r, "action", None) == ACTION
    ]


def _expected_warning(run_id: str) -> tuple:
    return (
        logging.WARNING,
        run_id,
        f"Run {run_id} has a stored input_params nested deeper than 63 levels; "
        "answered without the keys that nest past it",
    )


def _assert_nothing_of_the_value_logged(caplog) -> None:
    for record in caplog.records:
        assert MARKER not in record.getMessage()
        assert MARKER not in repr(vars(record))


PAST_BOUND = [64, 255, 256, 300, 2000]


@pytest.mark.parametrize("levels", PAST_BOUND, ids=[str(n) for n in PAST_BOUND])
async def test_the_detail_answers_a_run_stored_past_the_bound_with_input_params_withheld(
    client, caplog, levels
):
    run_id = await _seed(_stored(levels))
    caplog.set_level(logging.INFO)

    resp = await client.get(f"/runs/{run_id}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["input_params"], body["input_params_withheld"]) == (SHALLOW, True)
    assert MARKER not in resp.text
    assert _warnings(caplog) == [_expected_warning(run_id)]
    _assert_nothing_of_the_value_logged(caplog)
    assert await _stored_params(run_id) == _stored(levels)


@pytest.mark.parametrize("levels", PAST_BOUND, ids=[str(n) for n in PAST_BOUND])
async def test_the_list_answers_a_run_stored_past_the_bound_beside_a_shallow_one(
    client, caplog, levels
):
    """The deep run is answered withheld, the shallow run as stored with the flag
    false, `total` counts both, and a page of one still walks both."""
    shallow_id = await _seed({"HERD_name": "r2", "dry_run": True})
    deep_id = await _seed(_stored(levels))
    caplog.set_level(logging.INFO)

    resp = await client.get("/runs")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    answers = {
        item["id"]: (item["input_params"], item["input_params_withheld"]) for item in body["items"]
    }
    assert answers == {
        deep_id: (SHALLOW, True),
        shallow_id: ({"HERD_name": "r2", "dry_run": True}, False),
    }
    assert (body["total"], body["skip"], body["limit"]) == (2, 0, 50)
    assert MARKER not in resp.text
    assert _warnings(caplog) == [_expected_warning(deep_id)]
    _assert_nothing_of_the_value_logged(caplog)

    paged = []
    for skip in (0, 1):
        page = await client.get("/runs", params={"skip": skip, "limit": 1})
        assert page.status_code == 200, page.text
        assert page.json()["total"] == 2
        paged += [item["id"] for item in page.json()["items"]]
    assert sorted(paged) == sorted([deep_id, shallow_id])
    assert await _stored_params(deep_id) == _stored(levels)


async def test_a_run_stored_at_the_bound_is_answered_whole_with_no_warning(client, caplog):
    run_id = await _seed(_stored(BOUND))
    caplog.set_level(logging.INFO)
    for path in (f"/runs/{run_id}", "/runs"):
        resp = await client.get(path)
        assert resp.status_code == 200, resp.text
        body = resp.json() if path != "/runs" else resp.json()["items"][0]
        assert (body["input_params"], body["input_params_withheld"]) == (
            _stored(BOUND),
            False,
        )
    assert _warnings(caplog) == []


def _mock_pipeline(monkeypatch) -> MagicMock:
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


@pytest.mark.parametrize("path", ["/execute", "/execute/internal"])
async def test_an_execute_answers_its_new_run_whole_with_the_flag_false(
    client, monkeypatch, caplog, path
):
    """Arguments nested 300 levels are stored masked (cut at 32 levels), so the new
    run's answer is the whole stored value, the flag false and no warning."""
    _mock_pipeline(monkeypatch)
    caplog.set_level(logging.INFO)
    resp = await client.post(
        path,
        json={
            "device_id": DEVICE_ID,
            "action": "configure",
            "user_id": USER_ID,
            "method_kwargs": {"deep": _nested(300)},
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["input_params_withheld"] is False
    assert body["input_params"] == await _stored_params(body["id"])
    assert _warnings(caplog) == []


async def test_a_retry_of_a_run_answered_withheld_pushes_the_stored_arguments(
    client, monkeypatch, caplog
):
    """A run stored before masking with arguments 300 levels deep: its detail answers
    them withheld, and its retry hands the driver the arguments the row stores, never
    the answered copy, and answers its new run, stored masked, whole and flag false."""
    stored = {"method_kwargs": _nested(300), "method_kwargs_redacted": False, "dry_run": False}
    run_id = await _seed(stored, status="FAILED")
    detail = await client.get(f"/runs/{run_id}")
    assert (detail.json()["input_params"], detail.json()["input_params_withheld"]) == (
        {"method_kwargs_redacted": False, "dry_run": False},
        True,
    )
    assert _warnings(caplog) == [_expected_warning(run_id)]
    sandbox = _mock_pipeline(monkeypatch)
    caplog.clear()

    resp = await client.post(f"/runs/{run_id}/retry")

    assert resp.status_code == 200, resp.text
    assert sandbox.call_args.kwargs["method_kwargs"] == _nested(300)
    body = resp.json()
    assert body["id"] != run_id
    assert body["input_params_withheld"] is False
    assert body["input_params"] == await _stored_params(body["id"])
    assert _warnings(caplog) == []
    assert await _stored_params(run_id) == stored
