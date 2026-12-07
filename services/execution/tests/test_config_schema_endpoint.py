"""Tests for GET /drivers/{driver_id}/config-schema (issue #23, slice 2).

The internal-token endpoint inventory calls to read a driver's published config
schema. It resolves the cache via load_driver (a SHA256 hit avoids a
re-download), then reads config_schema_json back. Covered:

- 403 without the internal token
- has_schema/schema/source = driver when the cache holds a published schema
- has_schema=False, source=none when the driver published nothing
- fail-open: load_driver failure returns has_schema=False, not 5xx
"""

import io
import json
import uuid
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.driver_cache import DriverCache
from app.routers.executions import _require_internal_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

PUBLISHED_SCHEMA = {
    "type": "object",
    "properties": {"hostname": {"type": "string", "maxLength": 64}},
    "additionalProperties": False,
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


def _override_internal_token():
    return None


@pytest.fixture
async def db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def internal_client():
    app.dependency_overrides[_require_internal_token] = _override_internal_token
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def raw_client():
    """Client WITHOUT the internal-token override, to exercise the 403 path."""
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _params():
    return {"sha256": "abc", "filename": "driver.zip", "connection_type": "Management"}


@pytest.mark.asyncio
async def test_config_schema_requires_internal_token(raw_client):
    driver_id = uuid.uuid4()
    with patch("app.config.settings.internal_api_token", "real-token"):
        resp = await raw_client.get(
            f"/drivers/{driver_id}/config-schema",
            params=_params(),
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_config_schema_returns_published_schema(internal_client, db):
    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="abc",
            local_path="/tmp/driver",
            config_schema_json=json.dumps(PUBLISHED_SCHEMA),
        )
    )
    await db.commit()

    with patch(
        "app.routers.executions.load_driver",
        new=AsyncMock(return_value="/tmp/driver"),
    ):
        resp = await internal_client.get(
            f"/drivers/{driver_id}/config-schema",
            params=_params(),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_schema"] is True
    assert body["source"] == "driver"
    assert body["schema"] == PUBLISHED_SCHEMA
    assert body["driver_id"] == str(driver_id)
    assert body["sha256"] == "abc"


@pytest.mark.asyncio
async def test_config_schema_no_published_schema(internal_client, db):
    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="abc",
            local_path="/tmp/driver",
            config_schema_json=None,
        )
    )
    await db.commit()

    with patch(
        "app.routers.executions.load_driver",
        new=AsyncMock(return_value="/tmp/driver"),
    ):
        resp = await internal_client.get(
            f"/drivers/{driver_id}/config-schema",
            params=_params(),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_schema"] is False
    assert body["schema"] is None
    assert body["source"] == "none"


@pytest.mark.asyncio
async def test_config_schema_fail_open_on_load_error(internal_client):
    """A load_driver failure must NOT 5xx; inventory falls back to the registry."""
    driver_id = uuid.uuid4()
    with patch(
        "app.routers.executions.load_driver",
        new=AsyncMock(side_effect=RuntimeError("download failed")),
    ):
        resp = await internal_client.get(
            f"/drivers/{driver_id}/config-schema",
            params=_params(),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_schema"] is False
    assert body["source"] == "none"


# --- Through the real load_driver: a load that is refused never answers with the
# schema of the version still cached (issue #1821) ---

_MGMT_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def configure(self, **kwargs): return {"success": True}
    def backup(self): return {"success": True}
    def status(self): return {"reachable": True}
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested",
    ["mismatched-download", "not-a-sha256"],
)
async def test_config_schema_fails_open_and_never_answers_another_versions_schema(
    internal_client, db, tmp_path, requested
):
    """The cache holds version A with a published schema. A request for version B
    whose download does not hash to B, or a request whose sha256 is not a SHA256,
    fails open (has_schema False) rather than answering with A's schema, and A's
    entry is left as it was."""
    import hashlib

    driver_id = uuid.uuid4()
    entry = tmp_path / "version-a"
    entry.mkdir()
    sha_a = hashlib.sha256(b"version a").hexdigest()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256=sha_a,
            local_path=str(entry),
            config_schema_json=json.dumps(PUBLISHED_SCHEMA),
        )
    )
    await db.commit()
    sha256 = {
        "mismatched-download": hashlib.sha256(b"version b").hexdigest(),
        "not-a-sha256": "unknown",
    }[requested]
    # A package that would load and publish a schema of its own, so only the checks
    # stand between the request and an answer from it.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", _MGMT_DRIVER)
    download = AsyncMock(return_value=buf.getvalue())

    with (
        patch("app.services.driver_loader.download_driver_package", new=download),
        patch(
            "app.services.driver_loader.extract_config_schema_json",
            return_value=json.dumps({"type": "object", "title": "neither version"}),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        mock_settings.driver_cache_path = str(tmp_path / "cache")
        resp = await internal_client.get(
            f"/drivers/{driver_id}/config-schema",
            params={**_params(), "sha256": sha256},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert (body["has_schema"], body["schema"], body["source"]) == (False, None, "none")
    assert download.await_count == (1 if requested == "mismatched-download" else 0)
    db.expire_all()
    row = (await db.execute(DriverCache.__table__.select())).one()
    assert (row.sha256, row.local_path) == (sha_a, str(entry))
    assert entry.is_dir()
