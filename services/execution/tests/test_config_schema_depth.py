"""A driver's published config schema nests at most 64 levels (CFG-SCHEMA-14, issue
#1905).

The internal config-schema route answers the stored schema through pydantic's
serializer, which refuses an answer nested past 255 levels: a stored schema of 255
levels or more (the answer wraps it in one more) made the route answer 500. The
schema is now bounded where it is captured, `CONFIG_SCHEMA_MAX_DEPTH` levels (the
schema itself level 1), the bound the
package validation report already shows a published schema to (`REPORT_MAX_DEPTH`,
CFG-VAL-9), so a schema that report shows as present is the one a load captures. A
deeper schema is treated as a schema that is not an object is: nothing is stored, one
WARNING names the driver by id, and the load succeeds. A row captured before the bound
is read by the one reader, `get_driver_config_schema`, as no schema with one WARNING,
so the route answers `has_schema` false and a configure validates against the
registry, never a 500. No log record and no answer carries the schema.

Unit: the capture at 64, 65, 300, and 2000 levels with the sandbox answer patched; the
reader on rows seeded at the same depths and on a stored text too deep for the JSON
reader itself. Functional: the route through the real `load_driver` and the real
sandbox, a driver publishing a schema at each depth; the route on seeded rows; a
configure on a driver whose stored schema is too deep is judged by the registry.
"""

import io
import json
import logging
import uuid
import zipfile
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.driver_cache import DriverCache
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token
from app.services import execution_service as ex_service
from app.services.driver_loader import (
    CONFIG_SCHEMA_MAX_DEPTH,
    extract_config_schema_json,
    get_driver_config_schema,
)
from app.services.recipe_result import REPORT_MAX_DEPTH
from herd_common.device_config import PUBLISHED_SCHEMA_MAX_DEPTH
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

# Written at the innermost level of every deep schema: no answer and no log record
# may carry it.
MARKER = "schema-marker-3b8d"
# The bound as a number, not read from the module, so a change of it fails here.
BOUND = 64
CAPTURE_ACTION = "driver_config_schema_too_deep"
READ_ACTION = "stored_driver_config_schema_too_deep"


def _schema(levels: int) -> dict:
    """A schema object `levels` levels deep, itself level 1: a `type` key and one key
    whose value alternates arrays and objects below it, the marker string innermost."""
    value: Any = MARKER
    for level in range(levels, 1, -1):
        value = [value] if level % 2 else {"k": value}
    return {"type": "object", "deep": value}


def test_the_schema_builder_nests_exactly_the_levels_asked():
    for levels in (2, BOUND, BOUND + 1, 300):
        text = json.dumps(_schema(levels))
        assert sum(1 for ch in text[: text.index(MARKER)] if ch in "[{") == levels


def test_the_capture_bound_is_the_bound_the_validation_report_shows_a_schema_to():
    assert CONFIG_SCHEMA_MAX_DEPTH == REPORT_MAX_DEPTH == BOUND


def test_the_capture_bound_is_the_published_schemas_nesting_bound():
    """A schema capture stores is never refused for its nesting where it is judged
    (CFG-SCHEMA-16), and one the judging side refuses for it is never stored."""
    assert CONFIG_SCHEMA_MAX_DEPTH == PUBLISHED_SCHEMA_MAX_DEPTH == BOUND


def _records(caplog, action: str) -> list[tuple]:
    return [
        (r.levelno, r.driver_id, r.getMessage())
        for r in caplog.records
        if getattr(r, "action", None) == action
    ]


def _assert_nothing_of_the_schema_logged(caplog) -> None:
    for record in caplog.records:
        assert MARKER not in record.getMessage()
        assert MARKER not in repr(vars(record))


def _capture_warning(driver_id: uuid.UUID) -> tuple:
    return (
        logging.WARNING,
        str(driver_id),
        f"Driver {driver_id} published a config schema nested deeper than 64 levels; "
        "stored no schema",
    )


def _read_warning(driver_id: uuid.UUID) -> tuple:
    return (
        logging.WARNING,
        str(driver_id),
        f"Driver {driver_id} has a stored config schema nested deeper than 64 levels; "
        "read as no schema",
    )


# --- the capture -------------------------------------------------------------------


def _sandbox_answer(schema: dict) -> MagicMock:
    return MagicMock(
        return_value={"success": True, "output": {"has_schema": True, "schema": schema}}
    )


def test_a_schema_at_the_bound_is_captured_whole(caplog, tmp_path):
    caplog.set_level(logging.INFO)
    driver_id = uuid.uuid4()
    answer = _sandbox_answer(_schema(BOUND))
    with patch("app.services.driver_sandbox.extract_config_schema", answer):
        captured = extract_config_schema_json(tmp_path, driver_id=driver_id)
    assert json.loads(captured) == _schema(BOUND)
    assert _records(caplog, CAPTURE_ACTION) == []


PAST_BOUND = [BOUND + 1, 300, 2000]


@pytest.mark.parametrize("levels", PAST_BOUND, ids=[str(n) for n in PAST_BOUND])
def test_a_schema_past_the_bound_is_not_captured_and_logs_one_warning(caplog, tmp_path, levels):
    caplog.set_level(logging.INFO)
    driver_id = uuid.uuid4()
    answer = _sandbox_answer(_schema(levels))
    with patch("app.services.driver_sandbox.extract_config_schema", answer):
        captured = extract_config_schema_json(tmp_path, driver_id=driver_id)
    assert captured is None
    assert _records(caplog, CAPTURE_ACTION) == [_capture_warning(driver_id)]
    _assert_nothing_of_the_schema_logged(caplog)


# --- the reader --------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _seed(schema_json: str | None, sha256: str = "abc") -> uuid.UUID:
    """A cache row as a load before the bound could have stored it."""
    driver_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        session.add(
            DriverCache(
                driver_id=driver_id,
                sha256=sha256,
                local_path="/tmp/driver",
                config_schema_json=schema_json,
            )
        )
        await session.commit()
    return driver_id


async def _stored(driver_id: uuid.UUID) -> str | None:
    async with TestSessionLocal() as session:
        row = (
            await session.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
        ).scalar_one()
        return row.config_schema_json


# The JSON reader itself raises RecursionError on a text nested this deep, which no
# capture could have written but a row can hold. At 65,401 bytes it is within a
# published schema's size bound (CFG-SCHEMA-16), which the reader checks first.
TOO_DEEP_TO_READ = '{"a":' * 10_900 + "1" + "}" * 10_900


async def test_the_reader_answers_a_stored_schema_at_the_bound_whole(caplog):
    caplog.set_level(logging.INFO)
    driver_id = await _seed(json.dumps(_schema(BOUND)))
    async with TestSessionLocal() as session:
        assert await get_driver_config_schema(session, driver_id) == _schema(BOUND)
    assert _records(caplog, READ_ACTION) == []


@pytest.mark.parametrize("levels", [*PAST_BOUND, "unreadable"], ids=str)
async def test_the_reader_answers_a_stored_schema_past_the_bound_as_none_with_one_warning(
    caplog, levels
):
    text = TOO_DEEP_TO_READ if levels == "unreadable" else json.dumps(_schema(levels))
    driver_id = await _seed(text)
    caplog.set_level(logging.INFO)
    async with TestSessionLocal() as session:
        assert await get_driver_config_schema(session, driver_id) is None
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id)]
    _assert_nothing_of_the_schema_logged(caplog)
    assert await _stored(driver_id) == text


# --- the route ---------------------------------------------------------------------


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _params(sha256: str = "abc") -> dict:
    return {"sha256": sha256, "filename": "driver.zip", "connection_type": "Management"}


def _expected(driver_id: uuid.UUID, schema: dict | None, sha256: str = "abc") -> dict:
    return {
        "driver_id": str(driver_id),
        "sha256": sha256,
        "has_schema": schema is not None,
        "schema": schema,
        "source": "driver" if schema is not None else "none",
    }


async def test_the_route_answers_a_stored_schema_at_the_bound(client, caplog):
    driver_id = await _seed(json.dumps(_schema(BOUND)))
    caplog.set_level(logging.INFO)
    with patch.object(ex_router, "load_driver", new=AsyncMock(return_value="/tmp/driver")):
        resp = await client.get(f"/drivers/{driver_id}/config-schema", params=_params())
    assert (resp.status_code, resp.json()) == (200, _expected(driver_id, _schema(BOUND)))
    assert _records(caplog, READ_ACTION) == []


@pytest.mark.parametrize("levels", [*PAST_BOUND, "unreadable"], ids=str)
async def test_the_route_answers_a_stored_schema_past_the_bound_as_no_schema(
    client, caplog, levels
):
    """A row captured before the bound: 200 with `has_schema` false and one warning,
    never a 500; the row is left as it is."""
    text = TOO_DEEP_TO_READ if levels == "unreadable" else json.dumps(_schema(levels))
    driver_id = await _seed(text)
    caplog.set_level(logging.INFO)
    with patch.object(ex_router, "load_driver", new=AsyncMock(return_value="/tmp/driver")):
        resp = await client.get(f"/drivers/{driver_id}/config-schema", params=_params())
    assert (resp.status_code, resp.json()) == (200, _expected(driver_id, None))
    assert MARKER not in resp.text
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id)]
    _assert_nothing_of_the_schema_logged(caplog)
    assert await _stored(driver_id) == text


_DEEP_SCHEMA_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {{"success": True}}
    def logout(self): return {{"success": True}}
    def configure(self, **kwargs): return {{"success": True}}
    def backup(self): return {{"success": True}}
    def status(self): return {{"reachable": True}}

    @classmethod
    def config_schema(cls):
        value = {marker!r}
        for level in range({levels}, 1, -1):
            value = [value] if level % 2 else {{"k": value}}
        return {{"type": "object", "deep": value}}
"""


@pytest.mark.parametrize("levels", [BOUND, *PAST_BOUND], ids=str)
async def test_a_load_through_the_real_sandbox_captures_a_schema_only_within_the_bound(
    client, caplog, tmp_path, levels
):
    """The real `load_driver` and the real sandbox child: the driver's
    `config_schema()` builds the schema, the load succeeds at every depth, and the
    route answers the schema at the bound and `has_schema` false past it, with the
    cache row holding no schema and one capture warning."""
    import hashlib

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", _DEEP_SCHEMA_DRIVER.format(marker=MARKER, levels=levels))
    package = buf.getvalue()
    sha256 = hashlib.sha256(package).hexdigest()
    driver_id = uuid.uuid4()
    caplog.set_level(logging.INFO)

    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=package),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        mock_settings.driver_cache_path = str(tmp_path / "cache")
        resp = await client.get(f"/drivers/{driver_id}/config-schema", params=_params(sha256))

    within = levels == BOUND
    assert (resp.status_code, resp.json()) == (
        200,
        _expected(driver_id, _schema(levels) if within else None, sha256),
    )
    stored = await _stored(driver_id)
    assert (json.loads(stored) if stored else None) == (_schema(levels) if within else None)
    assert _records(caplog, CAPTURE_ACTION) == ([] if within else [_capture_warning(driver_id)])
    assert _records(caplog, READ_ACTION) == []
    if not within:
        assert MARKER not in resp.text
        _assert_nothing_of_the_schema_logged(caplog)


async def test_a_configure_on_a_driver_whose_stored_schema_is_too_deep_is_judged_by_the_registry(
    client, monkeypatch, caplog
):
    """The stored schema (which takes any key) is read as none, so the configure is
    validated against the Management registry, which refuses an unknown field: the
    run ends FAILED with the registry's refusal and the driver is never called."""
    driver_id = await _seed(json.dumps(_schema(300)))
    device = {
        "id": str(uuid.uuid4()),
        "name": "r1",
        "driver_id": str(driver_id),
        "driver_sha256": "abc",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value={"sections": []}))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    sandbox = MagicMock(side_effect=AssertionError("a refused configure calls no driver"))
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    caplog.set_level(logging.INFO)

    resp = await client.post(
        "/execute/internal",
        json={
            "device_id": device["id"],
            "user_id": str(uuid.uuid4()),
            "action": "configure",
            "method_kwargs": {"bogus": 1},
        },
    )

    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": "device 'r1': config failed schema validation at the top level: "
            "does not allow the field 'bogus'"
        },
    )
    assert sandbox.call_count == 0
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id)]
    _assert_nothing_of_the_schema_logged(caplog)
