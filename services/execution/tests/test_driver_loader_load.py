"""Tests for driver_loader.py: load_driver full flow and edge cases."""

import hashlib
import io
import json
import tempfile
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.driver_cache import DriverCache
from app.services.driver_loader import (
    DEFAULT_DRIVER_METADATA,
    DriverPackageError,
    download_driver_package,
    driver_load_failure_text,
    extract_config_schema_json,
    extract_driver_package,
    get_driver_config_schema,
    get_driver_metadata,
    is_permanent_load_failure,
    load_driver,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with TestSessionLocal() as session:
        yield session


VALID_L1_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def connect_ports(self, a, b): return {"success": True}
    def disconnect_ports(self, a, b): return {"success": True}
    def status(self): return {"reachable": True}
"""


MGMT_DRIVER_WITH_SCHEMA = """
class Driver:
    def __init__(self, context):
        self.context = context
    @classmethod
    def config_schema(cls):
        return {
            "type": "object",
            "properties": {"hostname": {"type": "string", "maxLength": 64}},
            "additionalProperties": False,
        }
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def configure(self, **kwargs): return {"success": True}
    def backup(self): return {"success": True}
    def status(self): return {"reachable": True}
"""

MGMT_DRIVER_NO_SCHEMA = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def configure(self, **kwargs): return {"success": True}
    def backup(self): return {"success": True}
    def status(self): return {"reachable": True}
"""

MGMT_DRIVER_BROKEN_SCHEMA = """
class Driver:
    def __init__(self, context):
        self.context = context
    @classmethod
    def config_schema(cls):
        raise RuntimeError("schema generation blew up")
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def configure(self, **kwargs): return {"success": True}
    def backup(self): return {"success": True}
    def status(self): return {"reachable": True}
"""


def _sha(data: bytes) -> str:
    """The SHA256 inventory records for a package of these bytes."""
    return hashlib.sha256(data).hexdigest()


def _make_zip(driver_code: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", driver_code)
    return buf.getvalue()


def _make_zip_with_metadata(driver_code: str, metadata: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", driver_code)
        zf.writestr("driver_metadata.json", json.dumps(metadata))
    return buf.getvalue()


# --- extract_driver_package edge cases ---


def test_extract_unsupported_format():
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "driver"
        with pytest.raises(ValueError, match="Unsupported package format"):
            extract_driver_package(b"data", "driver.exe", dest)


# --- download_driver_package ---


@pytest.mark.asyncio
async def test_download_driver_package_success():
    from unittest.mock import MagicMock

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"zipdata"
    mock_resp.raise_for_status = MagicMock()

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.driver_loader.httpx.AsyncClient", return_value=mock_client):
        result = await download_driver_package(uuid.uuid4())
    assert result == b"zipdata"


@pytest.mark.asyncio
async def test_download_driver_package_failure():
    from unittest.mock import MagicMock

    mock_resp = MagicMock()
    mock_resp.raise_for_status.side_effect = Exception("404 Not Found")

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.driver_loader.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(Exception, match="404"):
            await download_driver_package(uuid.uuid4())


# --- load_driver full flow ---


@pytest.mark.asyncio
async def test_load_driver_cache_hit(db):
    """Cache hit returns cached path without download."""
    driver_id = uuid.uuid4()
    with tempfile.TemporaryDirectory() as tmpdir:
        # Write a valid driver
        (Path(tmpdir) / "driver.py").write_text(VALID_L1_DRIVER)
        cache = DriverCache(driver_id=driver_id, sha256=_sha(b"cached"), local_path=tmpdir)
        db.add(cache)
        await db.commit()

        result = await load_driver(db, driver_id, _sha(b"cached"), "driver.zip", "Layer 1 Switch")
        assert result == tmpdir


@pytest.mark.asyncio
async def test_load_driver_download_and_cache(db):
    """Cache miss downloads, extracts, validates, and caches."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(VALID_L1_DRIVER)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            result = await load_driver(
                db, driver_id, _sha(zip_bytes), "driver.zip", "Layer 1 Switch"
            )
        assert Path(result).exists()
        assert (Path(result) / "driver.py").exists()

        # Verify cache entry was created
        check = await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
        row = check.scalar_one()
        assert row.sha256 == _sha(zip_bytes)
        assert row.local_path == result


@pytest.mark.asyncio
async def test_load_driver_download_failure(db):
    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(side_effect=Exception("Connection refused")),
        ),
    ):
        with pytest.raises(RuntimeError, match="Failed to download"):
            await load_driver(db, uuid.uuid4(), _sha(b"any"), "d.zip", "Layer 1 Switch")


@pytest.mark.asyncio
async def test_load_driver_extraction_failure(db):
    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=b"not a zip"),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            # A structurally invalid archive is a permanent package error, not a
            # transient RuntimeError (issue #279).
            with pytest.raises(DriverPackageError, match="Failed to extract"):
                await load_driver(
                    db, uuid.uuid4(), _sha(b"not a zip"), "driver.zip", "Layer 1 Switch"
                )


@pytest.mark.asyncio
async def test_load_driver_validation_failure(db):
    """Driver zip without required methods raises DriverPackageError (issue #279)."""
    bad_driver = """
class Driver:
    def __init__(self, context): pass
    def login(self): pass
"""
    zip_bytes = _make_zip(bad_driver)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            with pytest.raises(DriverPackageError, match="validation failed"):
                await load_driver(db, uuid.uuid4(), _sha(zip_bytes), "driver.zip", "Layer 1 Switch")


# --- Foreign exception text never reaches the raised message (issue #870) --
#
# load_driver's three raise sites that can embed a FOREIGN exception's text
# (download: httpx; extract: zipfile/tarfile/OSError; validate: whatever
# driver.py's own import raised) must keep only the exception's class name in
# the message that ultimately lands on the run row (execution_service.py
# stores str(e) verbatim on the driver-LOAD except branch). The full text
# still goes to the service log, which run_driver_action.py's precedent
# insists on checking via a real formatted JSONFormatter record, not just
# caplog's raw LogRecord attributes (extra-key dropping is invisible to
# caplog).

_SENTINEL = "http://secret-internal-host/leak"


@pytest.mark.asyncio
async def test_load_driver_download_failure_sanitizes_foreign_text(db, caplog):
    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(side_effect=Exception(f"boom at {_SENTINEL}")),
        ),
        caplog.at_level("ERROR"),
    ):
        with pytest.raises(RuntimeError) as exc:
            await load_driver(db, uuid.uuid4(), _sha(b"any"), "d.zip", "Layer 1 Switch")

    message = str(exc.value)
    assert message.endswith("Exception")
    assert _SENTINEL not in message

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert any(_SENTINEL in line for line in formatted)


@pytest.mark.asyncio
async def test_load_driver_extraction_failure_sanitizes_foreign_text(db, caplog):
    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=b"not a zip"),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
            patch(
                "app.services.driver_loader.extract_driver_package",
                side_effect=zipfile.BadZipFile(f"boom at {_SENTINEL}"),
            ),
            caplog.at_level("ERROR"),
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            with pytest.raises(DriverPackageError) as exc:
                await load_driver(
                    db, uuid.uuid4(), _sha(b"not a zip"), "driver.zip", "Layer 1 Switch"
                )

    message = str(exc.value)
    assert message.endswith("BadZipFile")
    assert _SENTINEL not in message

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert not any(_SENTINEL in line for line in formatted)
    assert any("(BadZipFile, 40 characters)" in line for line in formatted)
    assert (exc.value.cause_class, exc.value.__cause__, exc.value.__context__) == (
        "BadZipFile",
        None,
        None,
    )


@pytest.mark.asyncio
async def test_load_driver_validate_parse_failure_sanitizes_foreign_text(db, caplog):
    """driver.py failing to parse must not leak the parser's text into the
    DriverPackageError message; validate_driver keeps only the class name.
    The module's own parse seam (driver_structure._parse_source, never the
    stdlib ast module) is patched to carry the sentinel the way a real parser
    message could carry a container filesystem path or a fragment of the source."""
    zip_bytes = _make_zip(VALID_L1_DRIVER)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
            patch(
                "app.services.driver_structure._parse_source",
                side_effect=SyntaxError(_SENTINEL),
            ),
            caplog.at_level("ERROR"),
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            with pytest.raises(DriverPackageError) as exc:
                await load_driver(db, uuid.uuid4(), _sha(zip_bytes), "driver.zip", "Layer 1 Switch")
            # The failed load's own directory is removed.
            assert list(Path(cache_root).iterdir()) == []

    message = str(exc.value)
    assert message == "Driver validation failed: Failed to load driver.py: SyntaxError"
    assert _SENTINEL not in message

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert not any(_SENTINEL in line for line in formatted)
    assert any(f"(SyntaxError, {len(_SENTINEL)} characters)" in line for line in formatted)


@pytest.mark.asyncio
async def test_load_driver_never_runs_driver_code_in_process(db, tmp_path):
    """load_driver validates by parsing driver.py, never by importing it
    (issue #1114): a top-level side effect does not run in the execution
    process, and a top-level raise does not fail the load. The sandboxed
    config-schema step is patched out so any execution would be in-process."""
    flag = tmp_path / "ran.flag"
    driver_code = (
        f'open(r"{flag}", "w").write("ran")\n'
        'raise RuntimeError("top-level code ran")\n' + VALID_L1_DRIVER
    )
    zip_bytes = _make_zip(driver_code)
    cache_root = tmp_path / "cache"

    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=zip_bytes),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
        patch("app.services.driver_loader.extract_config_schema_json", return_value=None),
    ):
        mock_settings.driver_cache_path = str(cache_root)
        mock_settings.inventory_service_url = "http://test"
        mock_settings.internal_api_token = "token"
        result = await load_driver(
            db, uuid.uuid4(), _sha(zip_bytes), "driver.zip", "Layer 1 Switch"
        )

    assert (Path(result) / "driver.py").exists()
    assert not flag.exists()


@pytest.mark.asyncio
async def test_load_driver_refuses_archive_over_the_entry_ceiling(db, tmp_path):
    """An archive over an extraction ceiling is a permanent package error
    naming the limit's class only, and nothing is left in the cache (issue #1115)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", VALID_L1_DRIVER)
        zf.writestr("extra.txt", "x")
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=buf.getvalue()),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
        patch("app.services.driver_loader.MAX_ARCHIVE_ENTRIES", 1),
    ):
        mock_settings.driver_cache_path = str(cache_root)
        mock_settings.inventory_service_url = "http://test"
        mock_settings.internal_api_token = "token"
        with pytest.raises(DriverPackageError) as exc:
            await load_driver(db, driver_id, _sha(buf.getvalue()), "driver.zip", "Layer 1 Switch")

    assert str(exc.value) == f"Failed to extract driver {driver_id}: PackageLimitError"
    assert list(cache_root.iterdir()) == []


# --- config_schema_json capture (issue #23) ---


@pytest.mark.asyncio
async def test_load_driver_persists_published_config_schema(db):
    """A Management driver shipping config_schema() has its schema cached and
    readable via get_driver_config_schema."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(MGMT_DRIVER_WITH_SCHEMA)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            # status_check_timeout_seconds is read by the sandbox wrapper.
            mock_settings.status_check_timeout_seconds = 10
            mock_settings.execution_timeout_seconds = 30
            mock_settings.allow_driver_pip_install = False
            mock_settings.driver_rlimit_as_bytes = 0
            mock_settings.driver_rlimit_cpu_seconds = 0
            mock_settings.driver_rlimit_nofile = 0
            mock_settings.driver_rlimit_nproc = 0
            await load_driver(db, driver_id, _sha(zip_bytes), "driver.zip", "Management")

    row = (
        await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    ).scalar_one()
    assert row.config_schema_json is not None

    schema = await get_driver_config_schema(db, driver_id)
    assert schema is not None
    assert schema["properties"]["hostname"]["maxLength"] == 64


@pytest.mark.asyncio
async def test_load_driver_no_schema_leaves_column_null(db):
    """A Management driver without config_schema() caches NULL; the helper
    returns None so validation falls back to the registry."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(MGMT_DRIVER_NO_SCHEMA)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            mock_settings.status_check_timeout_seconds = 10
            mock_settings.execution_timeout_seconds = 30
            mock_settings.allow_driver_pip_install = False
            mock_settings.driver_rlimit_as_bytes = 0
            mock_settings.driver_rlimit_cpu_seconds = 0
            mock_settings.driver_rlimit_nofile = 0
            mock_settings.driver_rlimit_nproc = 0
            await load_driver(db, driver_id, _sha(zip_bytes), "driver.zip", "Management")

    row = (
        await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    ).scalar_one()
    assert row.config_schema_json is None
    assert await get_driver_config_schema(db, driver_id) is None


@pytest.mark.asyncio
async def test_get_driver_config_schema_missing_driver_returns_none(db):
    assert await get_driver_config_schema(db, uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_load_driver_updates_existing_cache(db):
    """If cache entry exists with different sha, it gets updated on new download."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(VALID_L1_DRIVER)

    # A row for another package version, whose directory is gone.
    cache = DriverCache(driver_id=driver_id, sha256=_sha(b"old"), local_path="/nonexistent")
    db.add(cache)
    await db.commit()

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            result = await load_driver(
                db, driver_id, _sha(zip_bytes), "driver.zip", "Layer 1 Switch"
            )
        assert Path(result).exists()


# --- config_schema extraction is fail-open: a broken schema never blocks a load ---


@pytest.mark.asyncio
async def test_load_driver_broken_config_schema_loads_and_stores_null(db):
    """The core invariant (issue #23): a driver whose config_schema() raises still
    loads successfully and caches config_schema_json as NULL, so validation falls
    back to the registry. The extraction failure is swallowed, never surfaced."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(MGMT_DRIVER_BROKEN_SCHEMA)

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            mock_settings.status_check_timeout_seconds = 10
            mock_settings.execution_timeout_seconds = 30
            mock_settings.allow_driver_pip_install = False
            mock_settings.driver_rlimit_as_bytes = 0
            mock_settings.driver_rlimit_cpu_seconds = 0
            mock_settings.driver_rlimit_nofile = 0
            mock_settings.driver_rlimit_nproc = 0
            # The load must succeed despite the broken schema.
            result = await load_driver(db, driver_id, _sha(zip_bytes), "driver.zip", "Management")
        assert Path(result).exists()

    row = (
        await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    ).scalar_one()
    assert row.config_schema_json is None
    assert await get_driver_config_schema(db, driver_id) is None


# --- extract_config_schema_json unit branches (fail-open) ---


def test_extract_config_schema_json_wrapper_exception_returns_none(caplog):
    """If the sandbox wrapper itself raises, extraction returns None (defensive)."""
    with patch(
        "app.services.driver_sandbox.extract_config_schema",
        side_effect=RuntimeError("sandbox spawn failed"),
    ):
        assert extract_config_schema_json(Path("/tmp/whatever"), driver_id=uuid.uuid4()) is None
    assert any("Config-schema extraction raised" in rec.message for rec in caplog.records)


def test_extract_config_schema_json_failed_run_returns_none(caplog):
    """A non-success extraction result (e.g. timeout) returns None."""
    with patch(
        "app.services.driver_sandbox.extract_config_schema",
        return_value={"success": False, "error": "timed out", "output": None},
    ):
        assert extract_config_schema_json(Path("/tmp/whatever"), driver_id=uuid.uuid4()) is None
    assert any("Config-schema extraction failed" in rec.message for rec in caplog.records)


def test_extract_config_schema_json_no_schema_returns_none():
    """A successful run reporting has_schema False returns None without warning."""
    with patch(
        "app.services.driver_sandbox.extract_config_schema",
        return_value={"success": True, "output": {"has_schema": False, "schema": None}},
    ):
        assert extract_config_schema_json(Path("/tmp/whatever"), driver_id=uuid.uuid4()) is None


def test_extract_config_schema_json_non_dict_schema_returns_none(caplog):
    """A driver that publishes a non-dict schema is ignored (returns None)."""
    with patch(
        "app.services.driver_sandbox.extract_config_schema",
        return_value={
            "success": True,
            "output": {"has_schema": True, "schema": ["not", "a", "dict"]},
        },
    ):
        assert extract_config_schema_json(Path("/tmp/whatever"), driver_id=uuid.uuid4()) is None
    assert any("non-dict config schema" in rec.message for rec in caplog.records)


def test_extract_config_schema_json_dict_schema_is_json_encoded():
    """A valid dict schema is returned JSON-encoded."""
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    with patch(
        "app.services.driver_sandbox.extract_config_schema",
        return_value={"success": True, "output": {"has_schema": True, "schema": schema}},
    ):
        out = extract_config_schema_json(Path("/tmp/whatever"), driver_id=uuid.uuid4())
    import json as _json

    assert _json.loads(out) == schema


# --- get_driver_config_schema / get_driver_metadata malformed-cache handling ---


@pytest.mark.asyncio
async def test_get_driver_config_schema_malformed_json_returns_none(db):
    """A cached row with non-JSON config_schema_json yields None, not an error."""
    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="s",
            local_path="/x",
            config_schema_json="{not valid json",
        )
    )
    await db.commit()
    assert await get_driver_config_schema(db, driver_id) is None


@pytest.mark.asyncio
async def test_get_driver_config_schema_non_dict_returns_none(db):
    """A cached config schema that decodes to a non-dict yields None."""
    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="s",
            local_path="/x",
            config_schema_json="[1, 2, 3]",
        )
    )
    await db.commit()
    assert await get_driver_config_schema(db, driver_id) is None


@pytest.mark.asyncio
async def test_get_driver_metadata_malformed_json_returns_default(db):
    """A cached row with non-JSON metadata_json falls back to the default shape."""
    from app.services.driver_loader import DEFAULT_DRIVER_METADATA

    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="s",
            local_path="/x",
            metadata_json="{bad json",
        )
    )
    await db.commit()
    assert await get_driver_metadata(db, driver_id) == dict(DEFAULT_DRIVER_METADATA)


@pytest.mark.asyncio
async def test_get_driver_metadata_non_dict_returns_default(db):
    """Cached metadata that decodes to a non-dict falls back to the default shape."""
    from app.services.driver_loader import DEFAULT_DRIVER_METADATA

    driver_id = uuid.uuid4()
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256="s",
            local_path="/x",
            metadata_json='"a string, not an object"',
        )
    )
    await db.commit()
    assert await get_driver_metadata(db, driver_id) == dict(DEFAULT_DRIVER_METADATA)


@pytest.mark.asyncio
async def test_load_driver_updates_existing_row_under_concurrent_insert(db):
    """The in-place update branch (load_driver: if existing) guards a race where a
    concurrent writer reinserts the cache row after get_cached_driver cleared it.
    We simulate that by stubbing get_cached_driver to a clean miss (no delete) while
    a row for this driver_id is already present, so the re-query at update time
    finds it and updates in place rather than inserting a duplicate."""
    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(VALID_L1_DRIVER)

    # A pre-existing row for this driver_id (the "concurrent writer's" insert).
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256=_sha(b"stale"),
            local_path="/stale",
            metadata_json=None,
            config_schema_json=None,
        )
    )
    await db.commit()

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.get_cached_driver",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            mock_settings.status_check_timeout_seconds = 10
            mock_settings.execution_timeout_seconds = 30
            mock_settings.allow_driver_pip_install = False
            mock_settings.driver_rlimit_as_bytes = 0
            mock_settings.driver_rlimit_cpu_seconds = 0
            mock_settings.driver_rlimit_nofile = 0
            mock_settings.driver_rlimit_nproc = 0
            await load_driver(db, driver_id, _sha(zip_bytes), "driver.zip", "Layer 1 Switch")

    rows = list(
        (await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id)))
        .scalars()
        .all()
    )
    # Exactly one row, updated in place (not a duplicate insert).
    assert len(rows) == 1
    assert rows[0].sha256 == _sha(zip_bytes)
    # The attempt's own directory, a sibling of the legacy <cache>/<driver id> path.
    assert Path(rows[0].local_path).name.startswith(f"{driver_id}-")


# --- Concurrent first loads (issue #1097) ---


def _patch_loader_settings(mock_settings, cache_root: str) -> None:
    mock_settings.driver_cache_path = cache_root
    mock_settings.inventory_service_url = "http://test"
    mock_settings.internal_api_token = "token"


@pytest.mark.asyncio
async def test_concurrent_first_loads_of_one_driver_both_succeed(tmp_path):
    """Two first loads of one driver, both past the cache miss before either writes
    the cache row: both succeed, one cache row exists, both callers get the SAME
    directory, and the loser's extraction is removed. Before the fix the second
    insert broke the unique driver_id and raised IntegrityError."""
    import asyncio

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    driver_id = uuid.uuid4()
    zip_bytes = _make_zip(VALID_L1_DRIVER)
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    # Both loads must be past get_cached_driver (a miss) before either proceeds.
    arrived = 0
    both_missed = asyncio.Event()

    async def _download(_driver_id):
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_missed.set()
        await both_missed.wait()
        return zip_bytes

    async def _load():
        async with sessions() as session:
            return await load_driver(
                session, driver_id, _sha(zip_bytes), "driver.zip", "Layer 1 Switch"
            )

    try:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(side_effect=_download),
            ),
            patch("app.services.driver_loader.extract_config_schema_json", return_value=None),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            _patch_loader_settings(mock_settings, str(cache_root))
            first, second = await asyncio.wait_for(asyncio.gather(_load(), _load()), 30)

        assert first == second
        assert Path(first).is_dir()
        assert (Path(first) / "driver.py").is_file()
        # Only the winner's extraction remains on disk.
        assert [p.name for p in cache_root.iterdir()] == [Path(first).name]
        async with sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(DriverCache).where(DriverCache.driver_id == driver_id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].local_path == first
        assert rows[0].sha256 == _sha(zip_bytes)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_load_driver_adopts_row_written_after_its_own_read(db, tmp_path):
    """The insert is insert-or-nothing: when a concurrent load commits the row
    between this load's read and its insert, the insert does nothing, the
    re-read finds the winner (same sha256, directory present), and this load
    returns the winner's directory and removes its own extraction."""
    from app.services import driver_loader

    driver_id = uuid.uuid4()
    winner_dir = tmp_path / f"{driver_id}-winner"
    winner_dir.mkdir()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    package = _make_zip(VALID_L1_DRIVER)
    real_read = driver_loader._read_cache_row
    calls = 0

    async def _read(session, did):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The concurrent winner commits right after our first read saw nothing.
            session.add(
                DriverCache(
                    driver_id=driver_id,
                    sha256=_sha(package),
                    local_path=str(winner_dir),
                    metadata_json=None,
                    config_schema_json=None,
                )
            )
            await session.commit()
            return None
        return await real_read(session, did)

    with (
        patch.object(driver_loader, "_read_cache_row", new=_read),
        patch.object(
            driver_loader,
            "download_driver_package",
            new=AsyncMock(return_value=package),
        ),
        patch.object(driver_loader, "extract_config_schema_json", return_value=None),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        _patch_loader_settings(mock_settings, str(cache_root))
        path = await load_driver(db, driver_id, _sha(package), "driver.zip", "Layer 1 Switch")

    assert path == str(winner_dir)
    assert list(cache_root.iterdir()) == []
    rows = (
        (await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id)))
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].local_path == str(winner_dir)


@pytest.mark.asyncio
async def test_load_driver_replaces_row_of_another_package_and_removes_its_directory(db, tmp_path):
    """A row for a different sha256 (or a missing directory) is updated in place to
    this load's directory, and the replaced directory is removed."""
    from app.services import driver_loader

    driver_id = uuid.uuid4()
    old_dir = tmp_path / f"{driver_id}-old"
    old_dir.mkdir()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    package = _make_zip(VALID_L1_DRIVER)
    db.add(
        DriverCache(
            driver_id=driver_id,
            sha256=_sha(b"old"),
            local_path=str(old_dir),
            metadata_json=None,
            config_schema_json=None,
        )
    )
    await db.commit()

    with (
        patch.object(driver_loader, "get_cached_driver", new=AsyncMock(return_value=None)),
        patch.object(
            driver_loader,
            "download_driver_package",
            new=AsyncMock(return_value=package),
        ),
        patch.object(driver_loader, "extract_config_schema_json", return_value=None),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        _patch_loader_settings(mock_settings, str(cache_root))
        path = await load_driver(db, driver_id, _sha(package), "driver.zip", "Layer 1 Switch")

    assert Path(path).parent == cache_root
    assert Path(path).is_dir()
    assert not old_dir.exists()
    row = (
        await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    ).scalar_one()
    assert row.sha256 == _sha(package)
    assert row.local_path == path


# --- A parser crash is a permanent load failure and leaks no directory (issue #1178) ---

# driver.py sources the parser itself cannot get through: a RecursionError and a
# MemoryError on CPython 3.12. Before #1178 both escaped load_driver bare, classed
# transient, and left the attempt's extraction directory behind on every retry.
_PARSER_CRASH_SOURCES = {
    "plus-chain": "x = " + "+".join(["1"] * 500_000) + "\nclass Driver:\n    pass\n",
    "unary-chain": "x = " + "-" * 200_000 + "1\nclass Driver:\n    pass\n",
}


def _patched_load(cache_root: str, package: bytes):
    """Patches for a cold-cache load of `package` into cache_root."""
    download = patch(
        "app.services.driver_loader.download_driver_package",
        new=AsyncMock(return_value=package),
    )
    settings_patch = patch("app.services.driver_loader.settings")
    return download, settings_patch


@pytest.mark.asyncio
@pytest.mark.parametrize("source", _PARSER_CRASH_SOURCES.values(), ids=_PARSER_CRASH_SOURCES)
async def test_load_driver_parser_crash_is_permanent_and_leaves_nothing(db, source):
    driver_id = uuid.uuid4()
    package = _make_zip(source)
    with tempfile.TemporaryDirectory() as cache_root:
        download, settings_patch = _patched_load(cache_root, package)
        with download, settings_patch as mock_settings:
            mock_settings.driver_cache_path = cache_root
            with pytest.raises(DriverPackageError) as exc:
                await load_driver(db, driver_id, _sha(package), "driver.zip", "Layer 1 Switch")
            assert list(Path(cache_root).iterdir()) == []

    assert is_permanent_load_failure(exc.value)
    assert driver_load_failure_text(exc.value) == "driver load failed: DriverPackageError"
    assert str(exc.value) in (
        "Driver validation failed: Failed to load driver.py: RecursionError",
        "Driver validation failed: Failed to load driver.py: MemoryError",
    )
    rows = (await db.execute(select(DriverCache))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_load_driver_three_parser_crash_loads_leave_no_directory(db):
    """Every retry of a package that can never load extracts afresh, so each one
    must clean up after itself."""
    driver_id = uuid.uuid4()
    with tempfile.TemporaryDirectory() as cache_root:
        package = _make_zip(_PARSER_CRASH_SOURCES["plus-chain"])
        download, settings_patch = _patched_load(cache_root, package)
        with download, settings_patch as mock_settings:
            mock_settings.driver_cache_path = cache_root
            for _ in range(3):
                with pytest.raises(DriverPackageError):
                    await load_driver(db, driver_id, _sha(package), "driver.zip", "Layer 1 Switch")
            assert list(Path(cache_root).iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "app.services.driver_loader.validate_driver",
        "app.services.driver_loader.read_driver_metadata",
        "app.services.driver_loader.extract_config_schema_json",
    ],
    ids=["validate", "metadata", "config-schema"],
)
async def test_load_driver_removes_the_directory_when_a_package_check_raises(db, target):
    """A check that raises (rather than returning errors) still removes the
    attempt's directory, and the exception reaches the caller unchanged, so a
    transient failure stays transient."""
    boom = RuntimeError("check crashed")
    zip_bytes = _make_zip(VALID_L1_DRIVER)
    with tempfile.TemporaryDirectory() as cache_root:
        download, settings_patch = _patched_load(cache_root, zip_bytes)
        with download, settings_patch as mock_settings, patch(target, side_effect=boom):
            mock_settings.driver_cache_path = cache_root
            with pytest.raises(RuntimeError) as exc:
                await load_driver(db, uuid.uuid4(), _sha(zip_bytes), "driver.zip", "Layer 1 Switch")
            assert list(Path(cache_root).iterdir()) == []
    assert exc.value is boom
    assert not is_permanent_load_failure(exc.value)


# --- The cache holds exactly the package version its SHA256 names (issue #1821) ---
#
# load_driver hashes the downloaded bytes before anything is extracted and compares the
# digest with the SHA256 it was given; the given value itself must be a SHA256 (64
# lowercase hexadecimal characters) before the cache is read. A row for another version
# is a miss that only a good load replaces.

PACKAGE_A = _make_zip(VALID_L1_DRIVER + "\nVERSION = 'a'\n")
PACKAGE_B = _make_zip(VALID_L1_DRIVER + "\nVERSION = 'b'\n")


def _cache_rows_snapshot(rows) -> list[tuple]:
    return sorted(
        (
            str(r.id),
            str(r.driver_id),
            r.sha256,
            r.local_path,
            r.metadata_json,
            r.config_schema_json,
        )
        for r in rows
    )


async def _all_cache_rows(db) -> list[tuple]:
    db.expire_all()
    return _cache_rows_snapshot((await db.execute(select(DriverCache))).scalars().all())


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


async def _load(db, cache_root: Path, download: AsyncMock, driver_id, sha256):
    """One load_driver call into cache_root with the download answered by `download`
    and the sandboxed schema step patched out."""
    from app.services import driver_loader

    with (
        patch.object(driver_loader, "download_driver_package", new=download),
        patch.object(driver_loader, "extract_config_schema_json", return_value=None),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        _patch_loader_settings(mock_settings, str(cache_root))
        return await load_driver(db, driver_id, sha256, "driver.zip", "Layer 1 Switch")


@pytest.mark.asyncio
async def test_a_download_whose_bytes_do_not_hash_to_the_expected_sha256_is_refused(db, tmp_path):
    """Bytes that do not hash to the SHA256 the load was given are never extracted,
    cached, or run: the load fails with the fixed text, transient, before extraction,
    and leaves no directory and no cache row."""
    from app.services import driver_loader
    from app.services.driver_loader import DriverDigestMismatchError

    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    extract = patch.object(
        driver_loader, "extract_driver_package", wraps=driver_loader.extract_driver_package
    )
    with extract as extract_spy, pytest.raises(DriverDigestMismatchError) as exc:
        await _load(db, cache_root, AsyncMock(return_value=PACKAGE_B), driver_id, _sha(PACKAGE_A))

    assert extract_spy.call_count == 0
    assert list(cache_root.iterdir()) == []
    assert await _all_cache_rows(db) == []
    assert isinstance(exc.value, RuntimeError)
    assert not is_permanent_load_failure(exc.value)
    assert driver_load_failure_text(exc.value) == "driver load failed: DriverDigestMismatchError"
    assert str(exc.value) == (
        f"Downloaded package for driver {driver_id} does not hash to the expected SHA256; "
        "nothing was extracted or cached"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("flip", [0, 31, -1], ids=["first-byte", "middle-byte", "last-byte"])
async def test_one_changed_byte_anywhere_in_the_download_is_refused(db, tmp_path, flip):
    """The whole download is hashed: one byte changed at its start, middle, or end."""
    from app.services.driver_loader import DriverDigestMismatchError

    changed = bytearray(PACKAGE_A)
    changed[flip] ^= 0x01
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    with pytest.raises(DriverDigestMismatchError):
        await _load(
            db, cache_root, AsyncMock(return_value=bytes(changed)), uuid.uuid4(), _sha(PACKAGE_A)
        )
    assert list(cache_root.iterdir()) == []
    assert await _all_cache_rows(db) == []


@pytest.mark.asyncio
async def test_a_download_whose_bytes_hash_to_the_expected_sha256_loads_and_is_recorded_under_it(
    db, tmp_path
):
    """The other side of the boundary: the same load with the matching bytes extracts
    them, records the row under that SHA256, and a second load is a hit with no
    download."""
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    download = AsyncMock(return_value=PACKAGE_A)
    path = await _load(db, cache_root, download, driver_id, _sha(PACKAGE_A))

    assert (Path(path) / "driver.py").read_text().endswith("VERSION = 'a'\n")
    rows = await _all_cache_rows(db)
    assert [(r[1], r[2], r[3]) for r in rows] == [(str(driver_id), _sha(PACKAGE_A), path)]
    again = await _load(db, cache_root, download, driver_id, _sha(PACKAGE_A))
    assert again == path
    assert download.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["digest-mismatch", "download-failure", "broken-package"],
)
async def test_a_failed_load_leaves_the_entry_for_another_version_exactly_as_it_was(
    db, tmp_path, outcome
):
    """No entry is removed before a load of the expected version succeeds: a mismatched
    download, a failed download, and a package that cannot load each leave the row and
    the directory of the version a device's template may still name untouched, and
    leave nothing of their own behind."""
    from app.services.driver_loader import DriverDigestMismatchError

    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    first = await _load(
        db, cache_root, AsyncMock(return_value=PACKAGE_A), driver_id, _sha(PACKAGE_A)
    )
    rows_before = await _all_cache_rows(db)
    tree_before = _tree(cache_root)

    broken = _make_zip("class NotADriver:\n    pass\n")
    download, expected, raised = {
        "digest-mismatch": (
            AsyncMock(return_value=PACKAGE_A),
            _sha(PACKAGE_B),
            DriverDigestMismatchError,
        ),
        "download-failure": (
            AsyncMock(side_effect=ConnectionError("down")),
            _sha(PACKAGE_B),
            RuntimeError,
        ),
        "broken-package": (AsyncMock(return_value=broken), _sha(broken), DriverPackageError),
    }[outcome]
    with pytest.raises(raised):
        await _load(db, cache_root, download, driver_id, expected)

    assert await _all_cache_rows(db) == rows_before
    assert _tree(cache_root) == tree_before
    assert [p.name for p in cache_root.iterdir()] == [Path(first).name]
    # The version the row names is still a hit, with no download.
    hit_download = AsyncMock()
    assert await _load(db, cache_root, hit_download, driver_id, _sha(PACKAGE_A)) == first
    assert hit_download.await_count == 0


@pytest.mark.asyncio
async def test_a_good_load_of_a_new_version_replaces_the_entry_and_removes_its_directory(
    db, tmp_path
):
    """What replaces an entry for another version, and when: the first load of the
    new version whose download hashes to it, updating the row in place and removing
    the old directory only after the new one is checked and recorded."""
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    old = await _load(db, cache_root, AsyncMock(return_value=PACKAGE_A), driver_id, _sha(PACKAGE_A))
    (row_id,) = [r[0] for r in await _all_cache_rows(db)]

    new = await _load(db, cache_root, AsyncMock(return_value=PACKAGE_B), driver_id, _sha(PACKAGE_B))

    assert new != old
    assert not Path(old).exists()
    assert (Path(new) / "driver.py").read_text().endswith("VERSION = 'b'\n")
    assert [(r[0], r[2], r[3]) for r in await _all_cache_rows(db)] == [
        (row_id, _sha(PACKAGE_B), new)
    ]


@pytest.mark.asyncio
async def test_mismatched_bytes_then_the_right_bytes_under_the_same_sha256_load_the_right_bytes(
    db, tmp_path
):
    """The issue's sequence: a load given A's SHA256 whose download returns B is
    refused; the next load with A's SHA256, the download now returning A, downloads
    again and runs A."""
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    from app.services.driver_loader import DriverDigestMismatchError

    with pytest.raises(DriverDigestMismatchError):
        await _load(db, cache_root, AsyncMock(return_value=PACKAGE_B), driver_id, _sha(PACKAGE_A))
    download = AsyncMock(return_value=PACKAGE_A)
    path = await _load(db, cache_root, download, driver_id, _sha(PACKAGE_A))

    assert download.await_count == 1
    assert (Path(path) / "driver.py").read_text().endswith("VERSION = 'a'\n")
    assert [p.name for p in cache_root.iterdir()] == [Path(path).name]


@pytest.mark.asyncio
async def test_an_entry_recorded_before_the_check_loads_once_more_and_is_replaced(db, tmp_path):
    """An entry migration 0026 marked (`unchecked`, not a SHA256) is a miss for every
    load: the first load downloads, checks, replaces the row in place, and removes the
    old directory; the next is a hit."""
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    old_dir = cache_root / f"{driver_id}-before-the-check"
    old_dir.mkdir()
    (old_dir / "driver.py").write_text(VALID_L1_DRIVER + "\nVERSION = 'unchecked'\n")
    db.add(DriverCache(driver_id=driver_id, sha256="unchecked", local_path=str(old_dir)))
    await db.commit()

    download = AsyncMock(return_value=PACKAGE_A)
    path = await _load(db, cache_root, download, driver_id, _sha(PACKAGE_A))

    assert download.await_count == 1
    assert path != str(old_dir)
    assert not old_dir.exists()
    assert [(r[2], r[3]) for r in await _all_cache_rows(db)] == [(_sha(PACKAGE_A), path)]
    assert await _load(db, cache_root, download, driver_id, _sha(PACKAGE_A)) == path
    assert download.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 31, 63])
async def test_a_download_one_hex_character_away_from_the_expected_sha256_is_refused(
    db, tmp_path, index
):
    """The whole digest is compared: an expected value equal to the download's own
    SHA256 but for ONE hexadecimal character, at the first, a middle, or the last
    position, is a mismatch: nothing extracted, no row."""
    from app.services import driver_loader
    from app.services.driver_loader import DriverDigestMismatchError

    real = _sha(PACKAGE_A)
    expected = real[:index] + ("0" if real[index] != "0" else "1") + real[index + 1 :]
    assert len(expected) == 64 and expected != real
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    extract = patch.object(
        driver_loader, "extract_driver_package", wraps=driver_loader.extract_driver_package
    )
    with extract as extract_spy, pytest.raises(DriverDigestMismatchError):
        await _load(db, cache_root, AsyncMock(return_value=PACKAGE_A), uuid.uuid4(), expected)

    assert extract_spy.call_count == 0
    assert list(cache_root.iterdir()) == []
    assert await _all_cache_rows(db) == []


# --- Replacing an entry for another version under concurrency (issue #1821) ---
#
# Every replace goes through ONE compare-and-swap UPDATE on the row id and the sha256
# and directory the load read, writing all four columns (CFG-LOAD-5, CFG-LOAD-6).


async def _file_engine(tmp_path):
    """A file-backed SQLite engine, so concurrent sessions are separate connections."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _schema_by_version(driver_dir, *, driver_id) -> str | None:
    """The schema step, patched: version X publishes a schema, every other none."""
    if "VERSION = 'x'" in (Path(driver_dir) / "driver.py").read_text():
        return json.dumps({"fields": {"x": {"type": "string"}}})
    return None


PACKAGE_X = _make_zip_with_metadata(
    VALID_L1_DRIVER + "\nVERSION = 'x'\n", {"supports_dry_run": False, "supports_vrf": True}
)
PACKAGE_Y = _make_zip(VALID_L1_DRIVER + "\nVERSION = 'y'\n")


async def _seed_entry_for_another_version(sessions, driver_id, cache_root: Path) -> Path:
    """The row migration 0026 leaves (`unchecked`), with its directory and the
    default metadata, the state every first load after the upgrade replaces."""
    old_dir = cache_root / f"{driver_id}-before"
    old_dir.mkdir()
    (old_dir / "driver.py").write_text(VALID_L1_DRIVER)
    async with sessions() as session:
        session.add(
            DriverCache(
                driver_id=driver_id,
                sha256="unchecked",
                local_path=str(old_dir),
                metadata_json=json.dumps(DEFAULT_DRIVER_METADATA),
                config_schema_json=None,
            )
        )
        await session.commit()
    return old_dir


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [2, 5])
async def test_concurrent_loads_of_one_version_over_another_versions_entry_share_one_directory(
    tmp_path, n
):
    """N loads of one version, every one past its read of the row for another version
    before any writes: one replaces the row, every other finds its write refused,
    re-reads, and adopts the winner. Every caller gets the same directory, it is the
    only one left on disk, and the replaced directory is gone."""
    import asyncio

    from app.services import driver_loader

    engine, sessions = await _file_engine(tmp_path)
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    old_dir = await _seed_entry_for_another_version(sessions, driver_id, cache_root)

    real_read = driver_loader._read_cache_row
    arrived = 0
    all_read = asyncio.Event()

    async def _read(session, did):
        nonlocal arrived
        row = await real_read(session, did)
        arrived += 1
        if arrived == n:
            all_read.set()
        await all_read.wait()
        return row

    async def _one():
        async with sessions() as session:
            return await load_driver(
                session, driver_id, _sha(PACKAGE_Y), "driver.zip", "Layer 1 Switch"
            )

    try:
        with (
            patch.object(
                driver_loader, "download_driver_package", new=AsyncMock(return_value=PACKAGE_Y)
            ),
            patch.object(driver_loader, "extract_config_schema_json", return_value=None),
            patch.object(driver_loader, "_read_cache_row", new=_read),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            _patch_loader_settings(mock_settings, str(cache_root))
            paths = await asyncio.wait_for(asyncio.gather(*[_one() for _ in range(n)]), 30)

        assert len(set(paths)) == 1
        assert [p.name for p in cache_root.iterdir()] == [Path(paths[0]).name]
        assert not old_dir.exists()
        async with sessions() as session:
            row = (await session.execute(select(DriverCache))).scalar_one()
        assert (row.sha256, row.local_path) == (_sha(PACKAGE_Y), paths[0])
        assert (Path(paths[0]) / "driver.py").read_text().endswith("VERSION = 'y'\n")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_versions_racing_leave_a_row_whose_four_columns_belong_to_one_version(
    tmp_path,
):
    """A load of Y reads the row for another version, then a load of X replaces that
    row completely (its own metadata declaring VRF support, and a schema), then the
    load of Y writes. Y's write must not land on the snapshot it read: the row ends
    holding Y's sha256, directory, metadata, and schema together, and only Y's
    directory is left. Writing only the columns that differ from a stale snapshot
    would leave Y's sha256 beside X's metadata and schema."""
    import asyncio

    from app.services import driver_loader

    engine, sessions = await _file_engine(tmp_path)
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    old_dir = await _seed_entry_for_another_version(sessions, driver_id, cache_root)

    real_read = driver_loader._read_cache_row
    y_has_read = asyncio.Event()
    x_is_done = asyncio.Event()
    reads = 0

    async def _read(session, did):
        nonlocal reads
        reads += 1
        row = await real_read(session, did)
        if reads == 1:
            # The load of Y: hold its snapshot until X has replaced the row.
            y_has_read.set()
            await x_is_done.wait()
        return row

    async def _one(package):
        async with sessions() as session:
            return await load_driver(
                session, driver_id, _sha(package), "driver.zip", "Layer 1 Switch"
            )

    try:
        with (
            patch.object(
                driver_loader,
                "download_driver_package",
                new=AsyncMock(side_effect=[PACKAGE_Y, PACKAGE_X]),
            ),
            patch.object(driver_loader, "extract_config_schema_json", new=_schema_by_version),
            patch.object(driver_loader, "_read_cache_row", new=_read),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            _patch_loader_settings(mock_settings, str(cache_root))
            y_task = asyncio.create_task(_one(PACKAGE_Y))
            await asyncio.wait_for(y_has_read.wait(), 30)
            x_path = await asyncio.wait_for(_one(PACKAGE_X), 30)
            x_is_done.set()
            y_path = await asyncio.wait_for(y_task, 30)

        async with sessions() as session:
            row = (await session.execute(select(DriverCache))).scalar_one()
        assert (row.sha256, row.local_path) == (_sha(PACKAGE_Y), y_path)
        assert json.loads(row.metadata_json) == DEFAULT_DRIVER_METADATA
        assert row.config_schema_json is None
        assert (Path(y_path) / "driver.py").read_text().endswith("VERSION = 'y'\n")
        assert [p.name for p in cache_root.iterdir()] == [Path(y_path).name]
        assert not old_dir.exists()
        assert not Path(x_path).exists()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_failed_commit_on_the_replace_leaves_the_entry_and_its_directory(db, tmp_path):
    """The replaced directory is removed only after the replace is committed: a commit
    that fails leaves the row and the directory of the other version exactly as they
    were, and removes this load's own extraction."""
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    await _load(db, cache_root, AsyncMock(return_value=PACKAGE_A), driver_id, _sha(PACKAGE_A))
    rows_before = await _all_cache_rows(db)
    tree_before = _tree(cache_root)

    real_commit = db.commit
    with (
        patch.object(db, "commit", new=AsyncMock(side_effect=ConnectionError("commit failed"))),
        pytest.raises(ConnectionError),
    ):
        await _load(db, cache_root, AsyncMock(return_value=PACKAGE_B), driver_id, _sha(PACKAGE_B))
    await db.rollback()
    assert db.commit == real_commit

    assert await _all_cache_rows(db) == rows_before
    assert _tree(cache_root) == tree_before


@pytest.mark.asyncio
async def test_a_row_changed_by_other_loads_on_every_try_is_left_to_them(db, tmp_path):
    """The compare-and-swap is retried a bounded number of times: when another load
    changes the row between every read and write, this load stops after
    CACHE_ROW_WRITE_ATTEMPTS reads, writes nothing over the other loads' row, and
    serves its own extraction for this call, unrecorded."""
    from app.services import driver_loader
    from app.services.driver_loader import CACHE_ROW_WRITE_ATTEMPTS
    from sqlalchemy import update

    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    db.add(DriverCache(driver_id=driver_id, sha256="unchecked", local_path="/gone"))
    await db.commit()

    real_read = driver_loader._read_cache_row
    reads = 0

    async def _read(session, did):
        nonlocal reads
        reads += 1
        row = await real_read(session, did)
        # Another load replaces the row right after this read.
        await session.execute(
            update(DriverCache)
            .where(DriverCache.driver_id == did)
            .values(sha256=_sha(b"other %d" % reads), local_path=f"/other-{reads}")
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return row

    with patch.object(driver_loader, "_read_cache_row", new=_read):
        import asyncio

        path = await asyncio.wait_for(
            _load(db, cache_root, AsyncMock(return_value=PACKAGE_A), driver_id, _sha(PACKAGE_A)),
            30,
        )

    assert reads == CACHE_ROW_WRITE_ATTEMPTS == 3
    assert Path(path).parent == cache_root
    assert (Path(path) / "driver.py").read_text().endswith("VERSION = 'a'\n")
    assert [(r[2], r[3]) for r in await _all_cache_rows(db)] == [
        (_sha(b"other %d" % reads), f"/other-{reads}")
    ]


# The value class the expected SHA256 is judged on, each refused before the cache is
# read: what a caller passes for a record without the key, and every near miss of the
# 64-lowercase-hexadecimal shape inventory records.
_HEX = _sha(b"a package")
_NOT_A_SHA256 = {
    "none": None,
    "empty": "",
    "unknown": "unknown",
    "placeholder": "sha256",
    "63-chars": _HEX[:63],
    "65-chars": _HEX + "0",
    "uppercase": _HEX.upper(),
    "non-hex-64": "g" * 64,
    "trailing-newline": _HEX + "\n",
    "leading-space": " " + _HEX[:63],
    "non-ascii-digit": "١" + _HEX[1:],
    "bytes": _HEX.encode(),
    "int": int(_HEX, 16),
    "migration-marker": "unchecked",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _NOT_A_SHA256.values(), ids=_NOT_A_SHA256)
async def test_an_expected_value_that_is_not_a_sha256_never_loads_and_never_hits_a_row(
    db, tmp_path, value
):
    """Refused with the fixed text before the cache is read and before any download,
    even when a row recorded under that very value exists with its directory: such a
    row is left exactly as it was and never served."""
    from app.services.driver_loader import DriverDigestInvalidError

    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    entry = cache_root / f"{driver_id}-entry"
    entry.mkdir()
    (entry / "driver.py").write_text(VALID_L1_DRIVER)
    if isinstance(value, str) and len(value) <= 64:
        db.add(DriverCache(driver_id=driver_id, sha256=value, local_path=str(entry)))
        await db.commit()
    rows_before = await _all_cache_rows(db)
    download = AsyncMock(return_value=PACKAGE_A)

    with pytest.raises(DriverDigestInvalidError) as exc:
        await _load(db, cache_root, download, driver_id, value)

    assert download.await_count == 0
    assert await _all_cache_rows(db) == rows_before
    assert _tree(cache_root) == {f"{entry.name}/driver.py": VALID_L1_DRIVER.encode()}
    assert isinstance(exc.value, RuntimeError)
    assert not is_permanent_load_failure(exc.value)
    assert driver_load_failure_text(exc.value) == "driver load failed: DriverDigestInvalidError"
    assert str(exc.value) == (
        f"Driver {driver_id} load refused: the SHA256 given is not 64 lowercase "
        "hexadecimal characters"
    )


@pytest.mark.parametrize("value", _NOT_A_SHA256.values(), ids=_NOT_A_SHA256)
def test_is_sha256_hex_refuses_every_near_miss(value):
    from app.services.driver_loader import is_sha256_hex

    assert is_sha256_hex(value) is False


@pytest.mark.parametrize("data", [b"", b"x", PACKAGE_A, PACKAGE_B], ids=["empty", "x", "a", "b"])
def test_is_sha256_hex_accepts_every_digest_inventory_records(data):
    from app.services.driver_loader import is_sha256_hex

    assert is_sha256_hex(hashlib.sha256(data).hexdigest()) is True
