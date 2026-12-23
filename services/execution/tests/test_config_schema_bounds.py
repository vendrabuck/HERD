"""A driver's published config schema is held to a published schema's structural
bounds where it is captured and where a stored one is read (CFG-SCHEMA-16).

`extract_config_schema_json` stores no schema past a bound
(`herd_common.device_config.published_schema_text`), with one WARNING naming the driver
by id and the bound's fixed text, and the load succeeds. The one reader,
`get_driver_config_schema`, reads a stored row past a bound as no schema the same way:
a text longer than the size bound before it is parsed, any other bound after. The row
is left as it is, the config-schema route answers `has_schema` false, and a configure
validates against the registry. No log record carries the schema.
"""

import json
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.driver_cache import DriverCache
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token
from app.services import driver_loader
from app.services.driver_loader import extract_config_schema_json, get_driver_config_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

MARKER = "schema-marker-6e21"
CAPTURE_ACTION = "driver_config_schema_too_large"
READ_ACTION = "stored_driver_config_schema_too_large"

# The bounds' texts as literals, so a change of one fails here.
TOO_LARGE = "published schema is larger than 65536 bytes of JSON"
TOO_MANY_OBJECTS = "published schema holds more than 200 JSON objects"
STRING_TOO_LONG = "published schema holds a string longer than 1024 characters"


def _sized(total: int) -> dict:
    """A schema whose JSON text is exactly `total` bytes."""
    schema: dict = {"type": "object", "title": MARKER, "x-filler": []}
    while len(json.dumps(schema)) + 1004 < total:
        schema["x-filler"].append("a" * 1000)
    schema["x-filler"].append("")
    schema["x-filler"][-1] = "a" * (total - len(json.dumps(schema)))
    assert len(json.dumps(schema)) == total
    return schema


def _objects(count: int) -> dict:
    return {"type": "object", "title": MARKER, "x-objects": [{} for _ in range(count - 1)]}


def _data_named_after_keywords() -> dict:
    """A schema of exactly 200 objects whose `default` holds booleans and lists under
    keys named after subschema keywords: they are data, and add nothing to the 200."""
    data = {"not": True, "items": [], "allOf": [True, False], "properties": {"a": True, "b": []}}
    schema = {**_objects(197), "default": data, "properties": {}}
    assert json.dumps(schema).count("{") == 200
    return schema


AT_THE_BOUNDS = {
    "size": _sized(65_536),
    "objects": _objects(200),
    "objects-with-data-named-after-keywords": _data_named_after_keywords(),
}
PAST_A_BOUND = {
    "size": (_sized(65_537), TOO_LARGE),
    "objects": (_objects(201), TOO_MANY_OBJECTS),
    "string": ({"type": "object", "title": MARKER, "description": "d" * 1025}, STRING_TOO_LONG),
}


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


def _capture_warning(driver_id: uuid.UUID, problem: str) -> tuple:
    return (
        logging.WARNING,
        str(driver_id),
        f"Driver {driver_id} published a config schema past a published schema's bounds "
        f"({problem}); stored no schema",
    )


def _read_warning(driver_id: uuid.UUID, problem: str) -> tuple:
    return (
        logging.WARNING,
        str(driver_id),
        f"Driver {driver_id} has a stored config schema past a published schema's bounds "
        f"({problem}); read as no schema",
    )


def _sandbox_answer(schema: dict) -> MagicMock:
    return MagicMock(
        return_value={"success": True, "output": {"has_schema": True, "schema": schema}}
    )


# --- the capture -------------------------------------------------------------------


@pytest.mark.parametrize("bound", list(AT_THE_BOUNDS))
def test_a_schema_at_the_bounds_is_captured_whole(caplog, tmp_path, bound):
    caplog.set_level(logging.INFO)
    driver_id = uuid.uuid4()
    with patch(
        "app.services.driver_sandbox.extract_config_schema", _sandbox_answer(AT_THE_BOUNDS[bound])
    ):
        captured = extract_config_schema_json(tmp_path, driver_id=driver_id)
    assert captured == json.dumps(AT_THE_BOUNDS[bound])
    assert _records(caplog, CAPTURE_ACTION) == []


@pytest.mark.parametrize("bound", list(PAST_A_BOUND))
def test_a_schema_past_a_bound_is_not_captured_and_logs_one_warning(caplog, tmp_path, bound):
    schema, problem = PAST_A_BOUND[bound]
    caplog.set_level(logging.INFO)
    driver_id = uuid.uuid4()
    with patch("app.services.driver_sandbox.extract_config_schema", _sandbox_answer(schema)):
        captured = extract_config_schema_json(tmp_path, driver_id=driver_id)
    assert captured is None
    assert _records(caplog, CAPTURE_ACTION) == [_capture_warning(driver_id, problem)]
    _assert_nothing_of_the_schema_logged(caplog)


# --- the reader --------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _seed(schema_json: str) -> uuid.UUID:
    """A cache row as a load before the bounds could have stored it."""
    driver_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        session.add(
            DriverCache(
                driver_id=driver_id,
                sha256="abc",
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


@pytest.mark.parametrize("bound", list(AT_THE_BOUNDS))
async def test_the_reader_answers_a_stored_schema_at_the_bounds_whole(caplog, bound):
    caplog.set_level(logging.INFO)
    driver_id = await _seed(json.dumps(AT_THE_BOUNDS[bound]))
    async with TestSessionLocal() as session:
        assert await get_driver_config_schema(session, driver_id) == AT_THE_BOUNDS[bound]
    assert _records(caplog, READ_ACTION) == []


@pytest.mark.parametrize("bound", list(PAST_A_BOUND))
async def test_the_reader_answers_a_stored_schema_past_a_bound_as_none_with_one_warning(
    caplog, bound
):
    schema, problem = PAST_A_BOUND[bound]
    text = json.dumps(schema)
    driver_id = await _seed(text)
    caplog.set_level(logging.INFO)
    async with TestSessionLocal() as session:
        assert await get_driver_config_schema(session, driver_id) is None
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id, problem)]
    _assert_nothing_of_the_schema_logged(caplog)
    assert await _stored(driver_id) == text


async def test_a_stored_text_past_the_size_bound_is_not_parsed(caplog, monkeypatch):
    text = json.dumps(_sized(65_537))
    driver_id = await _seed(text)

    def _no_parse(*args, **kwargs):
        raise AssertionError("a stored text past the size bound was parsed")

    monkeypatch.setattr(driver_loader.json, "loads", _no_parse)
    caplog.set_level(logging.INFO)
    async with TestSessionLocal() as session:
        assert await get_driver_config_schema(session, driver_id) is None
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id, TOO_LARGE)]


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


@pytest.mark.parametrize("bound", list(AT_THE_BOUNDS))
async def test_the_route_answers_a_stored_schema_at_the_bounds_whole(client, caplog, bound):
    driver_id = await _seed(json.dumps(AT_THE_BOUNDS[bound]))
    caplog.set_level(logging.INFO)
    params = {"sha256": "abc", "filename": "driver.zip", "connection_type": "Management"}
    with patch.object(ex_router, "load_driver", new=AsyncMock(return_value="/tmp/driver")):
        resp = await client.get(f"/drivers/{driver_id}/config-schema", params=params)
    assert resp.status_code == 200
    assert (resp.json()["has_schema"], resp.json()["schema"]) == (True, AT_THE_BOUNDS[bound])
    assert _records(caplog, READ_ACTION) == []


@pytest.mark.parametrize("bound", list(PAST_A_BOUND))
async def test_the_route_answers_a_stored_schema_past_a_bound_as_no_schema(client, caplog, bound):
    schema, problem = PAST_A_BOUND[bound]
    driver_id = await _seed(json.dumps(schema))
    caplog.set_level(logging.INFO)
    params = {"sha256": "abc", "filename": "driver.zip", "connection_type": "Management"}
    with patch.object(ex_router, "load_driver", new=AsyncMock(return_value="/tmp/driver")):
        resp = await client.get(f"/drivers/{driver_id}/config-schema", params=params)
    assert resp.status_code == 200
    assert resp.json() == {
        "driver_id": str(driver_id),
        "sha256": "abc",
        "has_schema": False,
        "schema": None,
        "source": "none",
    }
    assert _records(caplog, READ_ACTION) == [_read_warning(driver_id, problem)]
    _assert_nothing_of_the_schema_logged(caplog)
