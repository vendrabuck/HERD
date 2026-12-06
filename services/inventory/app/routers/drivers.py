import logging
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from herd_common.column_text import ColumnText, column_text
from herd_common.device_config import CONFIG_SCHEMAS
from herd_common.internal_auth import internal_token_matches
from herd_common.validation_errors import extends_body_limit
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.models.driver_package import FILENAME_MAX_LENGTH, NAME_MAX_LENGTH
from app.schemas.driver_package import DriverPackageInfo, DriverUpdate, PaginatedDriverResponse
from app.services.driver_service import (
    create_driver,
    delete_driver,
    download_driver,
    get_driver,
    list_drivers,
    replace_driver_file,
    update_driver,
)
from app.services.published_schema import published_schema_for_driver
from app.storage import FILE_NAME_MAX_BYTES

logger = logging.getLogger(__name__)

router = APIRouter(tags=["drivers"])

# The 422 details of an uploaded driver's file name longer than its column holds, in
# characters, and longer than the object store's file name component holds, in UTF-8
# bytes (INV-DRV-25).
FILENAME_TOO_LONG_DETAIL = f"Invalid file name: at most {FILENAME_MAX_LENGTH} characters"
FILENAME_TOO_MANY_BYTES_DETAIL = (
    f"Invalid file name: at most {FILE_NAME_MAX_BYTES} bytes in UTF-8, "
    "the most the driver store holds in a file name"
)


def _bounded_filename(file: UploadFile) -> str:
    """The upload's file name, or the 422 when it is longer than either judge of it
    holds (#1803): `driver_packages.filename`, which PostgreSQL holds to
    `FILENAME_MAX_LENGTH` characters (SQLSTATE 22001 at the commit, after the archive
    is already stored), and the object store, whose key ends in the file name and
    which holds that component to `FILE_NAME_MAX_BYTES` UTF-8 bytes (local storage's
    write fails with OSError 36 past it). The column is checked first, so a name past
    both gets its text; since a character is at least one byte, the byte bound is the
    tighter of the two. Refused here, before the archive is read, nothing is stored
    or written. The name's other rules are `_validate_filename`'s."""
    filename = file.filename or "driver.zip"
    if len(filename) > FILENAME_MAX_LENGTH:
        raise HTTPException(status_code=422, detail=FILENAME_TOO_LONG_DETAIL)
    if len(filename.encode("utf-8")) > FILE_NAME_MAX_BYTES:
        raise HTTPException(status_code=422, detail=FILENAME_TOO_MANY_BYTES_DETAIL)
    return filename


@router.get("/drivers", response_model=PaginatedDriverResponse)
async def get_drivers(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user_payload),
):
    """List all driver packages. Available to all authenticated users."""
    drivers, total = await list_drivers(db, skip=skip, limit=limit)
    return PaginatedDriverResponse(
        items=drivers,
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/drivers/{driver_id}", response_model=DriverPackageInfo)
async def get_driver_by_id(
    driver_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user_payload),
):
    """Get driver package metadata. Available to all authenticated users."""
    return await get_driver(db, driver_id)


@router.get("/drivers/{driver_id}/config-schema")
async def get_driver_config_schema_proxy(
    driver_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user_payload),
) -> dict:
    """Return the schema used to validate this driver's device configs.

    Prefers the driver-published config schema (proxied from execution); falls
    back to the hardcoded registry entry for the driver's connection_type when
    the driver publishes nothing or execution is unreachable (fail-open). Drives
    the config-editor UI. Available to all authenticated users; the validation
    write path uses the same resolver, not this HTTP route.
    """
    package = await get_driver(db, driver_id)
    published = await published_schema_for_driver(package)
    if published is not None:
        return {
            "driver_id": str(driver_id),
            "connection_type": package.connection_type,
            "schema": published,
            "source": "driver",
        }
    registry = CONFIG_SCHEMAS.get(package.connection_type)
    return {
        "driver_id": str(driver_id),
        "connection_type": package.connection_type,
        "schema": registry,
        "source": "registry" if registry is not None else "none",
    }


@router.post(
    "/drivers",
    response_model=DriverPackageInfo,
    status_code=status.HTTP_201_CREATED,
)
@extends_body_limit(lambda: settings.driver_max_size_bytes)
async def create_new_driver(
    file: UploadFile,
    name: Annotated[column_text(NAME_MAX_LENGTH), Form()],
    description: Annotated[ColumnText | None, Form()] = None,
    connection_type: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_admin),
):
    """Upload a new driver package. Admin only."""
    filename = _bounded_filename(file)
    file_data = await file.read()
    package = await create_driver(
        db,
        name,
        description,
        connection_type,
        filename,
        file_data,
        user.get("username", "unknown"),
        settings.driver_max_size_bytes,
    )
    logger.info(
        "Driver created: %s",
        package.name,
        extra={"action": "driver_create", "driver_id": str(package.id)},
    )
    return package


@router.put("/drivers/{driver_id}", response_model=DriverPackageInfo)
async def update_driver_metadata(
    driver_id: uuid.UUID,
    body: DriverUpdate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Update driver metadata. Admin only."""
    package = await update_driver(
        db,
        driver_id,
        body.name,
        body.description,
        body.connection_type,
        modified_by=uuid.UUID(payload["sub"]),
        description_set="description" in body.model_fields_set,
    )
    logger.info(
        "Driver updated: %s",
        driver_id,
        extra={"action": "driver_update", "driver_id": str(driver_id)},
    )
    return package


@router.put("/drivers/{driver_id}/file", response_model=DriverPackageInfo)
@extends_body_limit(lambda: settings.driver_max_size_bytes)
async def replace_driver_file_endpoint(
    driver_id: uuid.UUID,
    file: UploadFile,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_admin),
):
    """Replace a driver package file. Admin only."""
    filename = _bounded_filename(file)
    file_data = await file.read()
    package = await replace_driver_file(
        db,
        driver_id,
        filename,
        file_data,
        user.get("username", "unknown"),
        settings.driver_max_size_bytes,
    )
    logger.info(
        "Driver file replaced: %s",
        driver_id,
        extra={"action": "driver_file_replace", "driver_id": str(driver_id)},
    )
    return package


def _attachment(filename: str) -> str:
    """The `Content-Disposition` of a package download, as Starlette's `FileResponse`
    builds it: `attachment; filename="<name>"` for a name that URL quoting leaves as
    it is, else `attachment; filename*=utf-8''<percent-encoded UTF-8>` (RFC 6266). A
    header is sent in latin-1, so a name with any other character, which an upload
    takes (INV-DRV-25), used to make both download routes answer 500."""
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


@router.get("/drivers/{driver_id}/download")
async def download_driver_file(
    driver_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_user_payload),
):
    """Download a driver package file. Available to all authenticated users."""
    package, data = await download_driver(db, driver_id)
    content_type = "application/zip" if package.filename.endswith(".zip") else "application/gzip"
    return Response(
        content=data,
        media_type=content_type,
        headers={"Content-Disposition": _attachment(package.filename)},
    )


@router.get("/drivers/{driver_id}/internal-download")
async def download_driver_file_internal(
    driver_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Download a driver package file. Internal service-to-service endpoint."""
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    package, data = await download_driver(db, driver_id)
    content_type = "application/zip" if package.filename.endswith(".zip") else "application/gzip"
    return Response(
        content=data,
        media_type=content_type,
        headers={"Content-Disposition": _attachment(package.filename)},
    )


@router.delete(
    "/drivers/{driver_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_driver_by_id(
    driver_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """Delete a driver package. Admin only. Fails if templates reference it."""
    await delete_driver(db, driver_id)
    logger.info(
        "Driver deleted: %s",
        driver_id,
        extra={"action": "driver_delete", "driver_id": str(driver_id)},
    )
