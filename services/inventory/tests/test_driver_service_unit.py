"""Unit tests for driver_service.py."""

import io
import json
import tarfile
import uuid
import zipfile
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.template import DeviceTemplate
from app.services.driver_service import (
    _parse_driver_metadata,
    _validate_connection_type,
    _validate_filename,
    create_driver,
    delete_driver,
    download_driver,
    get_driver,
    list_drivers,
    replace_driver_file,
    update_driver,
)
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- Validation ---


def test_validate_filename_zip():
    _validate_filename("driver.zip")  # should not raise


def test_validate_filename_tar_gz():
    _validate_filename("driver.tar.gz")  # should not raise


def test_validate_filename_invalid():
    with pytest.raises(HTTPException) as exc:
        _validate_filename("driver.exe")
    assert exc.value.status_code == 422


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.zip",
        "../../etc/evil.zip",
        "sub/evil.zip",
        "a\\b.zip",
        "~/evil.zip",
    ],
)
def test_validate_filename_rejects_path_traversal(bad_name):
    # The filename becomes part of the storage key, so traversal segments and
    # path separators must be rejected at the API boundary (CWE-22).
    with pytest.raises(HTTPException) as exc:
        _validate_filename(bad_name)
    assert exc.value.status_code == 422


def test_validate_connection_type_valid():
    _validate_connection_type("Management")  # should not raise
    _validate_connection_type("Layer 1 Switch")


def test_validate_connection_type_invalid():
    with pytest.raises(HTTPException) as exc:
        _validate_connection_type("InvalidType")
    assert exc.value.status_code == 422


# --- _parse_driver_metadata ---


def _zip_with_metadata(meta) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver_metadata.json", json.dumps(meta) if not isinstance(meta, str) else meta)
    return buf.getvalue()


def _targz_with_metadata(meta, *, include_file: bool = True) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if include_file:
            payload = (json.dumps(meta) if not isinstance(meta, str) else meta).encode("utf-8")
            info = tarfile.TarInfo(name="driver_metadata.json")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        else:
            other = b"x"
            info = tarfile.TarInfo(name="other.txt")
            info.size = len(other)
            tf.addfile(info, io.BytesIO(other))
    return buf.getvalue()


def test_parse_driver_metadata_reads_a_zip():
    data = _zip_with_metadata({"supports_dry_run": True})
    assert _parse_driver_metadata("d.zip", data) == {"supports_dry_run": True}


def test_parse_driver_metadata_reads_a_targz():
    data = _targz_with_metadata({"supports_vrf": True})
    assert _parse_driver_metadata("d.tar.gz", data) == {"supports_vrf": True}


def test_parse_driver_metadata_zip_missing_metadata_reads_as_empty():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "hi")
    assert _parse_driver_metadata("d.zip", buf.getvalue()) == {}


def test_parse_driver_metadata_targz_missing_metadata_reads_as_empty():
    data = _targz_with_metadata({}, include_file=False)
    assert _parse_driver_metadata("d.tgz", data) == {}


def test_parse_driver_metadata_targz_metadata_is_directory_reads_as_empty():
    """A `driver_metadata.json` tar member that is a directory extracts to None."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="driver_metadata.json")
        info.type = tarfile.DIRTYPE
        tf.addfile(info)
    assert _parse_driver_metadata("d.tar.gz", buf.getvalue()) == {}


def test_parse_driver_metadata_unrecognized_extension_reads_as_empty():
    assert _parse_driver_metadata("d.txt", b"whatever") == {}


def test_parse_driver_metadata_malformed_json_reads_as_empty():
    assert _parse_driver_metadata("d.zip", _zip_with_metadata("{not json")) == {}


def test_parse_driver_metadata_non_dict_metadata_reads_as_empty():
    assert _parse_driver_metadata("d.zip", _zip_with_metadata([1, 2, 3])) == {}


def test_parse_driver_metadata_corrupt_zip_reads_as_empty():
    assert _parse_driver_metadata("d.zip", b"not a zip at all") == {}


# --- create_driver ---


@pytest.mark.asyncio
async def test_create_driver_success():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Test",
                "desc",
                "Management",
                "test.zip",
                b"zipdata",
                "admin",
                10_000_000,
            )
            assert driver.name == "Test"
            assert driver.connection_type == "Management"
            # A package with no parseable metadata declares no capability.
            assert driver.supports_dry_run is False
            assert driver.supports_vrf is False


@pytest.mark.asyncio
async def test_create_driver_persists_the_declared_capability_flags():
    """ADR 0014 addendum X-G (issue #755): supports_vrf rides the same upload
    parse as supports_dry_run, so execution can read it without re-extracting."""
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "VrfCapable",
                "desc",
                "Layer 3 Switch",
                "vrf.zip",
                _zip_with_metadata({"supports_dry_run": True, "supports_vrf": True}),
                "admin",
                10_000_000,
            )
            assert driver.supports_dry_run is True
            assert driver.supports_vrf is True


@pytest.mark.asyncio
async def test_the_two_capability_flags_are_read_independently():
    # A flag a package declares false, or does not declare, stays False. That is load-bearing
    # for supports_vrf: every shipped L3 signature ends in **_, so a driver handed
    # a `virtual_router` keyword it never declared would swallow it in silence.
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            dry_run_only = await create_driver(
                db,
                "DryRunOnly",
                "desc",
                "Layer 3 Switch",
                "dry.zip",
                _zip_with_metadata({"supports_dry_run": True, "supports_vrf": False}),
                "admin",
                10_000_000,
            )
            vrf_only = await create_driver(
                db,
                "VrfOnly",
                "desc",
                "Layer 3 Switch",
                "vrf.zip",
                _zip_with_metadata({"supports_vrf": True}),
                "admin",
                10_000_000,
            )
    assert (dry_run_only.supports_dry_run, dry_run_only.supports_vrf) == (True, False)
    assert (vrf_only.supports_dry_run, vrf_only.supports_vrf) == (False, True)


@pytest.mark.asyncio
async def test_create_driver_file_too_large():
    async with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            await create_driver(
                db,
                "Big",
                "desc",
                "Management",
                "big.zip",
                b"x" * 1001,
                "admin",
                1000,
            )
        assert exc.value.status_code == 422
        assert "too large" in exc.value.detail


@pytest.mark.asyncio
async def test_create_driver_duplicate_name():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            with patch("app.services.driver_service.delete_object"):
                await create_driver(
                    db,
                    "Dup",
                    "desc",
                    "Management",
                    "dup.zip",
                    b"data",
                    "admin",
                    10_000_000,
                )
                with pytest.raises(HTTPException) as exc:
                    await create_driver(
                        db,
                        "Dup",
                        "other",
                        "Management",
                        "dup2.zip",
                        b"data",
                        "admin",
                        10_000_000,
                    )
                assert exc.value.status_code == 409


# --- get_driver ---


@pytest.mark.asyncio
async def test_get_driver_not_found():
    async with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            await get_driver(db, uuid.uuid4())
        assert exc.value.status_code == 404


# --- update_driver ---


@pytest.mark.asyncio
async def test_update_driver_metadata():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Orig",
                "desc",
                "Management",
                "test.zip",
                b"data",
                "admin",
                10_000_000,
            )
            updated = await update_driver(db, driver.id, name="Renamed", description="new desc")
            assert updated.name == "Renamed"
            assert updated.description == "new desc"


@pytest.mark.asyncio
async def test_update_driver_connection_type():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Drv",
                "desc",
                "Management",
                "test.zip",
                b"data",
                "admin",
                10_000_000,
            )
            updated = await update_driver(
                db,
                driver.id,
                name=None,
                description=None,
                connection_type="Layer 1 Switch",
            )
            assert updated.connection_type == "Layer 1 Switch"


@pytest.mark.asyncio
async def test_update_driver_invalid_connection_type():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Drv",
                "desc",
                "Management",
                "test.zip",
                b"data",
                "admin",
                10_000_000,
            )
            with pytest.raises(HTTPException) as exc:
                await update_driver(
                    db,
                    driver.id,
                    name=None,
                    description=None,
                    connection_type="BadType",
                )
            assert exc.value.status_code == 422


# --- replace_driver_file ---


@pytest.mark.asyncio
async def test_replace_driver_file_success():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            with patch("app.services.driver_service.delete_object"):
                driver = await create_driver(
                    db,
                    "Drv",
                    "desc",
                    "Management",
                    "old.zip",
                    b"old",
                    "admin",
                    10_000_000,
                )
                updated = await replace_driver_file(
                    db,
                    driver.id,
                    "new.zip",
                    b"newdata",
                    "admin",
                    10_000_000,
                )
                assert updated.filename == "new.zip"
                assert updated.size_bytes == len(b"newdata")


@pytest.mark.asyncio
async def test_replace_driver_file_too_large():
    async with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            await replace_driver_file(
                db,
                uuid.uuid4(),
                "new.zip",
                b"x" * 100,
                "admin",
                10,
            )
        assert exc.value.status_code == 422
        assert "too large" in exc.value.detail


@pytest.mark.asyncio
async def test_replace_driver_file_swallows_delete_error_for_old_key():
    """A failing delete of the superseded object must not abort the replace."""
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Drv",
                "desc",
                "Management",
                "old.zip",
                b"old",
                "admin",
                10_000_000,
            )
        with (
            patch("app.services.driver_service.upload_object"),
            patch(
                "app.services.driver_service.delete_object",
                side_effect=RuntimeError("minio down"),
            ),
        ):
            updated = await replace_driver_file(
                db,
                driver.id,
                "new.zip",
                b"newdata",
                "admin",
                10_000_000,
            )
        assert updated.filename == "new.zip"


# --- delete_driver ---


@pytest.mark.asyncio
async def test_delete_driver_swallows_storage_delete_error():
    """A storage delete failure must not block removing the DB row."""
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "DelErr",
                "desc",
                "Management",
                "del.zip",
                b"data",
                "admin",
                10_000_000,
            )
        with patch(
            "app.services.driver_service.delete_object",
            side_effect=RuntimeError("minio down"),
        ):
            await delete_driver(db, driver.id)
        with pytest.raises(HTTPException):
            await get_driver(db, driver.id)


@pytest.mark.asyncio
async def test_delete_driver_success():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            with patch("app.services.driver_service.delete_object"):
                driver = await create_driver(
                    db,
                    "Del",
                    "desc",
                    "Management",
                    "del.zip",
                    b"data",
                    "admin",
                    10_000_000,
                )
                await delete_driver(db, driver.id)
                with pytest.raises(HTTPException):
                    await get_driver(db, driver.id)


@pytest.mark.asyncio
async def test_delete_driver_with_template_refs():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "InUse",
                "desc",
                "Management",
                "in.zip",
                b"data",
                "admin",
                10_000_000,
            )
            # Create a template referencing this driver
            tmpl = DeviceTemplate(
                name="T1",
                template_type="device",
                driver_id=driver.id,
                sections=[],
            )
            db.add(tmpl)
            await db.commit()
            with pytest.raises(HTTPException) as exc:
                await delete_driver(db, driver.id)
            assert exc.value.status_code == 409
            assert "templates still reference" in exc.value.detail


# --- list_drivers ---


@pytest.mark.asyncio
async def test_list_drivers_empty():
    async with TestSessionLocal() as db:
        drivers, total = await list_drivers(db)
        assert drivers == []
        assert total == 0


@pytest.mark.asyncio
async def test_list_drivers_pagination():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            for i in range(3):
                await create_driver(
                    db,
                    f"D{i}",
                    "desc",
                    "Management",
                    f"d{i}.zip",
                    b"data",
                    "admin",
                    10_000_000,
                )
            drivers, total = await list_drivers(db, skip=1, limit=1)
            assert len(drivers) == 1
            assert total == 3


# --- download_driver ---


@pytest.mark.asyncio
async def test_download_driver_success():
    async with TestSessionLocal() as db:
        with patch("app.services.driver_service.upload_object"):
            driver = await create_driver(
                db,
                "Dl",
                "desc",
                "Management",
                "dl.zip",
                b"filedata",
                "admin",
                10_000_000,
            )
            with patch("app.services.driver_service.download_object", return_value=b"filedata"):
                pkg, data = await download_driver(db, driver.id)
                assert data == b"filedata"
                assert pkg.id == driver.id


# --- scoping: a driver's checks read the templates of that driver only ---


async def _driver(db, name: str, connection_type: str = "Management"):
    with patch("app.services.driver_service.upload_object"):
        return await create_driver(
            db, name, None, connection_type, f"{name}.zip", b"data", "admin", 10_000_000
        )


@pytest.mark.asyncio
async def test_driver_checks_read_only_the_templates_of_that_driver():
    """INV-DRV-11 and INV-DRV-13: a driver no template uses may change its connection
    type and be deleted while another driver is held by a device template and by a
    dynamic template; that driver keeps both refusals."""
    async with TestSessionLocal() as db:
        free = await _driver(db, "Free")
        used = await _driver(db, "Used")
        recipe = await _driver(db, "Recipe", "Hypervisor")
        db.add(DeviceTemplate(name="T1", template_type="device", driver_id=used.id, sections=[]))
        db.add(DeviceTemplate(name="T2", template_type="dynamic", driver_id=recipe.id, sections=[]))
        await db.commit()
        free_id, used_id = free.id, used.id

        # Hypervisor and back: neither direction sees another driver's templates.
        changed = await update_driver(db, free_id, None, None, connection_type="Hypervisor")
        assert changed.connection_type == "Hypervisor"
        changed = await update_driver(db, free_id, None, None, connection_type="Management")
        assert changed.connection_type == "Management"
        with patch("app.services.driver_service.delete_object"):
            await delete_driver(db, free_id)
        with pytest.raises(HTTPException) as gone:
            await get_driver(db, free_id)
        assert gone.value.status_code == 404

        with pytest.raises(HTTPException) as refused:
            await update_driver(db, used_id, None, None, connection_type="Hypervisor")
        assert refused.value.status_code == 409
        with pytest.raises(HTTPException) as refused:
            await delete_driver(db, used_id)
        assert refused.value.status_code == 409


@pytest.mark.parametrize(
    "metadata, told",
    [
        (b'"MARKER-VALUE \xff"', "(UnicodeDecodeError, its message has "),
        (b"MARKER-VALUE", "(JSONDecodeError, its message has "),
    ],
    ids=["not-utf8", "not-json"],
)
def test_an_uploaded_metadata_file_that_cannot_be_read_is_logged_by_class_and_length(
    metadata, told, caplog
):
    """CFG-SBX-13: no part of the record, its arguments included, holds the file's text."""
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as zf:
        zf.writestr("driver_metadata.json", metadata)
    with caplog.at_level("DEBUG"):
        assert _parse_driver_metadata("d.zip", package.getvalue()) == {}
    [record] = [r for r in caplog.records if r.name == "app.services.driver_service"]
    assert told in record.getMessage()
    assert "MARKER-VALUE" not in record.getMessage() + repr(vars(record))
