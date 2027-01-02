"""Postgres-live proof, through execution's own routes, that a run of each kind leaves no
driver's text in the log and reads as it always has (CFG-SBX-13).

Each driver of `tests/_driver_text_cases.py` runs in the real sandbox behind
`POST /execute`, and `GET /runs/{id}` and `GET /runs/{id}/commands` read the run back from
PostgreSQL: its status, its error, its output, and its transcript hold what the run rules
say, a marker included where they say so, while no record of any logger holds the marker. A
package validation through its route answers the report with the text in it, and its records
hold none either.

Used ledger (docs/specs/TESTING.md): the suite runs in a scratch schema of its own (issue
#2245). Each test seeds a run of another device and asserts that it is unchanged. Inventory,
the template read, the driver load, and the driver metadata are stubs.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import base64
import io
import json
import uuid
import zipfile
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers import validation as validation_router
from app.routers.executions import _require_internal_token, get_current_user_payload
from app.services import execution_service as ex_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_text_cases import MARKER, SHORT_TIMEOUT_SECONDS, TEXT_CASES, ServiceLog

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
CASES = {case.name: case for case in TEXT_CASES}
# The run's output, where the method's answer was read.
OUTPUTS = {
    "good_answer": {"success": True, "note": MARKER, "reachable": True},
    "long_good_answer": {"success": True, "note": MARKER * 100000},
    "returned_failure": {"success": False, "error": MARKER, "note": MARKER},
    "transcript_lines": {"success": True},
}


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def scratch():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)
    async with scratch_schema(PG_DSN, Base.metadata, "driver_log") as schema:
        yield schema


@pytest.fixture
async def session_factory(scratch):
    engine = create_async_engine(PG_DSN, connect_args={"server_settings": {"search_path": scratch}})
    await assert_connected_schema(engine, scratch)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def foreign_run(session_factory):
    """A run of another device, which no test here may change."""
    run_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            ExecutionRun(
                id=run_id,
                device_id=uuid.uuid4(),
                driver_id=uuid.uuid4(),
                driver_sha256="sha",
                action="status",
                status="SUCCESS",
                user_id=uuid.uuid4(),
                input_params={},
                output='{"reachable": true}',
                completed_at=datetime.now(timezone.utc),
                initiator="user",
            )
        )
        await session.commit()
    yield
    async with session_factory() as session:
        run = await session.get(ExecutionRun, run_id)
    assert (run.status, run.error, run.output) == ("SUCCESS", None, '{"reachable": true}')


@pytest.fixture
async def client(session_factory, foreign_run, monkeypatch):
    for name in ("execution_timeout_seconds", "validate_dry_run_timeout_seconds"):
        monkeypatch.setattr(settings, name, SHORT_TIMEOUT_SECONDS)
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value={"sections": []}))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))

    async def _get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[validation_router._require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("name", list(CASES))
async def test_a_run_of_each_kind_leaves_no_text_in_the_log_and_reads_as_before(
    client, monkeypatch, tmp_path, name
):
    case = CASES[name]
    (tmp_path / "driver.py").write_text(case.source)
    device = {
        "id": str(uuid.uuid4()),
        "name": "edge-log",
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=str(tmp_path)))
    body = {"device_id": device["id"], "user_id": ADMIN_PAYLOAD["sub"], "action": "login"}
    with ServiceLog() as log:
        answer = await client.post("/execute", json=body)
        assert answer.status_code == 201, answer.text
        run_id = answer.json()["id"]
        stored = (await client.get(f"/runs/{run_id}")).json()
        commands = (await client.get(f"/runs/{run_id}/commands")).json()
    for run in (answer.json(), stored):
        assert (run["status"], run["error"]) == (case.status, case.error)
        output = run["output"] and json.loads(run["output"])
        assert output == OUTPUTS.get(name)
    written = [(row["command"], row["response"]) for row in commands]
    assert written == ([(MARKER, MARKER)] if name == "transcript_lines" else [])
    assert log.holding(MARKER) == []
    assert log.telling(run_id)


@pytest.mark.parametrize(
    "name, error",
    [
        ("raise_in_the_method", f"ValueError: {MARKER}"),
        ("exit_three_with_stderr", f"driver process exited with status 3: {MARKER}"),
        (
            "exit_three_after_the_answer",
            f'driver process exited with status 3: {{"note": "{MARKER}"}}',
        ),
    ],
)
async def test_a_validation_report_keeps_its_text_and_the_log_holds_none(client, name, error):
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as zf:
        zf.writestr("driver.py", CASES[name].source)
        zf.writestr("driver_metadata.json", json.dumps({"supports_dry_run": True}))
    body = {
        "package_b64": base64.b64encode(package.getvalue()).decode(),
        "filename": "recipe.zip",
        "connection_type": "Hypervisor",
    }
    with ServiceLog() as log:
        answer = await client.post("/internal/validate-package", json=body)
    assert answer.status_code == 200, answer.text
    assert answer.json()["dry_run"]["methods"][0]["error"] == error
    assert log.holding(MARKER) == []
