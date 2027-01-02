"""End-to-end proof that a driver-LOAD failure never stores foreign exception
text on the ExecutionRun row (the driver-load follow-up to issue #840's
class-name-only rule).

run_driver_action's `except (DriverPackageError, ValueError, RuntimeError) as
e:` branch (execution_service.py) builds a fixed, HERD-authored string
carrying only a class name (the underlying `__cause__`'s class, else e's own
class) and stores that on the run row; driver_loader.py's own raise sites are
already class-name-only too (issue #878, proven in isolation by
test_driver_loader_load.py), so this is defense in depth at the boundary, not
a substitute for that discipline. This file drives the REAL load_driver
through the REAL run_driver_action so a regression at either layer shows up
here as a leaked sentinel on the persisted row, not just on a raised
exception's __str__.
"""

import hashlib
import tempfile
import uuid
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.database import Base
from app.services.execution_service import run_driver_action
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

DEVICE_ID = uuid.uuid4()
DRIVER_ID = uuid.uuid4()
USER_ID = uuid.uuid4()

SENTINEL = "http://secret-internal-host/leak"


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


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _device_data(driver_sha256: str = _sha(b"any package")) -> dict:
    return {
        "id": str(DEVICE_ID),
        "driver_id": str(DRIVER_ID),
        "driver_sha256": driver_sha256,
        "driver_filename": "driver.zip",
        "connection_type": "Layer 1 Switch",
        "field_data": {},
        "name": "dev",
    }


def _template_data() -> dict:
    return {"sections": []}


def _make_zip(driver_code: str) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", driver_code)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_run_driver_action_download_failure_stores_class_name_only(db, caplog):
    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(side_effect=Exception(f"boom at {SENTINEL}")),
        ),
        caplog.at_level("ERROR"),
    ):
        run = await run_driver_action(
            db, _device_data(), _template_data(), "status", USER_ID, initiator="user"
        )

    assert run.status == "FAILED"
    assert SENTINEL not in (run.error or "")
    assert run.error == "driver load failed: Exception"

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert any(SENTINEL in line for line in formatted)


@pytest.mark.asyncio
async def test_run_driver_action_extraction_failure_stores_class_name_only(db, caplog):
    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=b"not a zip"),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
            patch(
                "app.services.driver_loader.extract_driver_package",
                side_effect=zipfile.BadZipFile(f"boom at {SENTINEL}"),
            ),
            caplog.at_level("ERROR"),
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            run = await run_driver_action(
                db,
                _device_data(_sha(b"not a zip")),
                _template_data(),
                "status",
                USER_ID,
                initiator="user",
            )

    assert run.status == "FAILED"
    assert SENTINEL not in (run.error or "")
    assert run.error == "driver load failed: BadZipFile"

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert not any(SENTINEL in line for line in formatted)
    assert any("(BadZipFile, 40 characters)" in line for line in formatted)


@pytest.mark.asyncio
async def test_run_driver_action_validate_parse_failure_stores_class_name_only(db, caplog):
    # driver.py is parsed, never imported (issue #1114); the module's own parse
    # seam (_parse_source, never the stdlib ast module) is patched to carry the
    # sentinel the way the parser's real message could carry a path.
    zip_bytes = _make_zip("class Driver:\n    pass\n")

    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=zip_bytes),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
            patch(
                "app.services.driver_structure._parse_source",
                side_effect=SyntaxError(SENTINEL),
            ),
            caplog.at_level("ERROR"),
        ):
            mock_settings.driver_cache_path = cache_root
            mock_settings.inventory_service_url = "http://test"
            mock_settings.internal_api_token = "token"
            run = await run_driver_action(
                db,
                _device_data(_sha(zip_bytes)),
                _template_data(),
                "status",
                USER_ID,
                initiator="user",
            )

    assert run.status == "FAILED"
    assert SENTINEL not in (run.error or "")
    assert run.error == "driver load failed: DriverPackageError"

    from herd_common.logging import JSONFormatter

    formatted = [JSONFormatter("execution").format(r) for r in caplog.records]
    assert not any(SENTINEL in line for line in formatted)
    assert any(f"(SyntaxError, {len(SENTINEL)} characters)" in line for line in formatted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        "x = " + "+".join(["1"] * 500_000) + "\nclass Driver:\n    pass\n",
        "x = " + "-" * 200_000 + "1\nclass Driver:\n    pass\n",
    ],
    ids=["plus-chain", "unary-chain"],
)
async def test_run_driver_action_parser_crash_stores_the_permanent_load_text(db, source):
    """A driver.py the parser cannot get through (a RecursionError or MemoryError
    inside ast.parse) is a broken package (issue #1178): the row reads like any
    other unparseable driver.py. Before #1178 the first stored `driver load
    failed: RecursionError` and the second escaped the load branch as
    `execution failed: MemoryError`."""
    package = _make_zip(source)
    with tempfile.TemporaryDirectory() as cache_root:
        with (
            patch(
                "app.services.driver_loader.download_driver_package",
                new=AsyncMock(return_value=package),
            ),
            patch("app.services.driver_loader.settings") as mock_settings,
        ):
            mock_settings.driver_cache_path = cache_root
            run = await run_driver_action(
                db,
                _device_data(_sha(package)),
                _template_data(),
                "status",
                USER_ID,
                initiator="user",
            )

    assert run.status == "FAILED"
    assert run.error == "driver load failed: DriverPackageError"


# --- The run records a download that does not hash to the device's SHA256 (issue #1821) ---


@pytest.mark.asyncio
async def test_run_driver_action_records_a_download_that_does_not_hash_to_the_devices_sha256(
    db, tmp_path
):
    """The device names package A; the download returns B (a driver file replaced
    between the device read and the download). The run is FAILED with the fixed text,
    keeps the SHA256 the device named, no driver call is made, and nothing is cached."""
    from app.models.driver_cache import DriverCache
    from sqlalchemy import select

    package_a = _make_zip("class Driver:\n    pass\n# a\n")
    package_b = _make_zip("class Driver:\n    pass\n# b\n")
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    sandbox = MagicMock()
    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=package_b),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
        patch("app.services.execution_service.execute_driver_method", new=sandbox),
    ):
        mock_settings.driver_cache_path = str(cache_root)
        run = await run_driver_action(
            db, _device_data(_sha(package_a)), _template_data(), "status", USER_ID, initiator="user"
        )

    assert run.status == "FAILED"
    assert run.error == "driver load failed: DriverDigestMismatchError"
    assert run.driver_sha256 == _sha(package_a)
    assert sandbox.call_count == 0
    assert list(cache_root.iterdir()) == []
    assert (await db.execute(select(DriverCache))).scalars().all() == []


@pytest.mark.asyncio
async def test_run_driver_action_for_a_device_record_without_a_sha256_never_loads(db):
    """A device record without `driver_sha256` reaches the loader as the caller's
    `unknown` fallback, which is not a SHA256: the run is FAILED with the fixed text
    and nothing is downloaded."""
    device = _device_data()
    del device["driver_sha256"]
    download = AsyncMock()
    with patch("app.services.driver_loader.download_driver_package", new=download):
        run = await run_driver_action(
            db, device, _template_data(), "status", USER_ID, initiator="user"
        )

    assert run.status == "FAILED"
    assert run.error == "driver load failed: DriverDigestInvalidError"
    assert run.driver_sha256 == "unknown"
    assert download.await_count == 0
