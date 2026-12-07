import gzip
import hashlib
import io
import json
import logging
import tarfile
import uuid
import zipfile
from typing import IO

from fastapi import HTTPException
from herd_common.bounded_tar import (
    DRIVER_PACKAGE_CEILINGS,
    TAR_READ_LIMIT_TEXT,
    BoundedTarWalk,
    TarCeilingError,
    TarReadLimitError,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.models.driver_package import VALID_CONNECTION_TYPES, ConnectionType, DriverPackage
from app.models.template import DeviceTemplate
from app.services.db_refusal import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    read_committed,
    sqlstate_of,
)
from app.storage import delete_object, download_object, run_on_storage_thread, upload_object

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".zip", ".tar.gz"}


# The largest driver_metadata.json the upload will read (issue #1180). The archive is
# capped compressed (DRIVER_MAX_SIZE_BYTES), but a small, highly compressible entry
# could otherwise expand in memory in this process. A real metadata file is a few
# hundred bytes. It must not exceed MAX_TAR_READ_BYTES: a tar member is read in one
# call of at most its declared size through herd_common's BoundedTarStream.
MAX_DRIVER_METADATA_BYTES = 1024 * 1024

METADATA_TOO_LARGE_DETAIL = (
    f"driver_metadata.json is larger than {MAX_DRIVER_METADATA_BYTES} bytes; nothing was stored"
)
TAR_READ_LIMIT_DETAIL = f"Driver package has a {TAR_READ_LIMIT_TEXT}; nothing was stored"


def tar_ceiling_detail(exc: TarCeilingError) -> str:
    """The 422 detail of a .tar.gz refused at one of herd_common's
    DRIVER_PACKAGE_CEILINGS (issue #1649): fixed for each ceiling, naming it and its
    value, never any text from the archive."""
    return f"Driver package has {exc}; nothing was stored"


class _MetadataTooLargeError(ValueError):
    """driver_metadata.json declares, or holds, more than MAX_DRIVER_METADATA_BYTES."""


def _read_metadata_bytes(stream: IO[bytes], declared_size: int) -> bytes:
    """Read one metadata entry, never more than MAX_DRIVER_METADATA_BYTES plus one byte.

    The declared size (zip ``file_size``, tar ``size``) is checked first, so an entry
    declaring too much is refused before anything is decompressed for it; then the
    read itself is capped, so an entry whose header understates what it holds is
    refused rather than read whole. The cap also bounds the work behind the read:
    zipfile returns at most the central directory's ``file_size``, but it inflates up
    to the size it is asked for before truncating, so an unbounded read of an entry
    that understates its size would inflate the whole stream. tarfile reads exactly
    a member's ``size``.
    """
    if declared_size > MAX_DRIVER_METADATA_BYTES:
        raise _MetadataTooLargeError
    raw = stream.read(MAX_DRIVER_METADATA_BYTES + 1)
    if len(raw) > MAX_DRIVER_METADATA_BYTES:
        raise _MetadataTooLargeError
    return raw


def _read_tar_metadata(raw: IO[bytes]) -> bytes | None:
    """The bytes of the last driver_metadata.json in the decompressed tar stream `raw`,
    or None when there is none or the last one is not a regular file.

    The last one, because it is the one execution's extraction leaves on disk (a later
    file of the same name overwrites an earlier one) and the one ``TarFile.getmember``
    returned here before issue #1649. A tar names its members only as it reaches them,
    so the walk goes to the end of the archive to know which is last; it holds one
    member at a time, and the bytes of at most one metadata entry, under herd_common's
    DRIVER_PACKAGE_CEILINGS (``BoundedTarWalk``). A metadata entry is read when it is
    reached, through ``_read_metadata_bytes``; one over MAX_DRIVER_METADATA_BYTES is
    remembered, not read, and refused only when it is the last. An entry of that name
    that is not a regular file (a directory, a link) reads as no metadata: following a
    link would make tarfile look back through members the walk no longer holds.
    """
    found: bytes | None = None
    oversized = False
    with BoundedTarWalk(raw, DRIVER_PACKAGE_CEILINGS) as walk:
        for member in walk:
            if member.name != "driver_metadata.json":
                continue
            found, oversized = None, False
            if not member.isreg():
                continue
            try:
                found = _read_tar_member(walk.tar, member)
            except _MetadataTooLargeError:
                oversized = True
    if oversized:
        raise _MetadataTooLargeError
    return found


def _read_tar_member(tar: tarfile.TarFile, member: tarfile.TarInfo) -> bytes | None:
    """One regular tar member read through ``_read_metadata_bytes``, or None when
    tarfile gives no reader for it. A declared size over the bound is refused before
    tarfile opens a reader, and the reader is closed before the walk goes on."""
    if member.size > MAX_DRIVER_METADATA_BYTES:
        raise _MetadataTooLargeError
    extracted = tar.extractfile(member)
    if extracted is None:
        return None
    with extracted:
        return _read_metadata_bytes(extracted, member.size)


def _parse_driver_metadata(filename: str, file_data: bytes) -> dict:
    """Peek inside a driver package for `driver_metadata.json` and return it.

    Returns an empty dict on any failure: unrecognized archive, malformed JSON,
    missing metadata file, a top-level value that is not an object, or anything
    else surprising. Every capability flag read from the result is therefore
    opt-in and closed by default.

    Three failures are refused instead, with a 422 that names the bound and nothing
    stored (issue #1180), because they are about the package's size, not its
    content: a metadata entry over MAX_DRIVER_METADATA_BYTES (declared or read); a
    tar header record over MAX_TAR_READ_BYTES, which the tar is read through
    ``herd_common.bounded_tar.open_bounded_tar`` to refuse at its header block,
    before it is read into memory (issue #1279); and a tar past one of
    ``DRIVER_PACKAGE_CEILINGS`` (entries, uncompressed stream bytes, extended header
    bytes in front of one member, pax global header bytes, a pax global header that
    sets a member size, or a sparse member), which the walk refuses before it reads
    past the ceiling (issue #1649).
    """
    lower = filename.lower()
    try:
        if lower.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(file_data)) as zf:
                try:
                    info = zf.getinfo("driver_metadata.json")
                except KeyError:
                    return {}
                with zf.open(info) as entry:
                    raw = _read_metadata_bytes(entry, info.file_size)
        elif lower.endswith(".tar.gz") or lower.endswith(".tgz"):
            with gzip.GzipFile(fileobj=io.BytesIO(file_data), mode="rb") as gz:
                found = _read_tar_metadata(gz)
            if found is None:
                return {}
            raw = found
        else:
            return {}
        meta = json.loads(raw.decode("utf-8"))
    except _MetadataTooLargeError:
        raise HTTPException(status_code=422, detail=METADATA_TOO_LARGE_DETAIL)
    except TarReadLimitError:
        raise HTTPException(status_code=422, detail=TAR_READ_LIMIT_DETAIL)
    except TarCeilingError as exc:
        raise HTTPException(status_code=422, detail=tar_ceiling_detail(exc))
    except Exception as exc:
        logger.info("driver upload: could not parse driver_metadata.json (%s)", exc)
        return {}
    if not isinstance(meta, dict):
        return {}
    return meta


def _parse_supports_dry_run(filename: str, file_data: bytes) -> bool:
    """The package's `supports_dry_run` claim, False unless explicitly declared.

    Only drivers that declare `supports_dry_run: true` are eligible for dry-run
    scheduling.
    """
    return bool(_parse_driver_metadata(filename, file_data).get("supports_dry_run", False))


def _parse_supports_vrf(filename: str, file_data: bytes) -> bool:
    """The package's `supports_vrf` claim, False unless explicitly declared.

    ADR 0014 addendum X-G (issue #755): a Layer 3 driver that declares this
    accepts the `virtual_router` keyword on configure_route/remove_route.
    Execution passes the keyword ONLY to a declaring driver: every shipped L3
    signature ends in `**_`, so a non-declaring driver would swallow it in
    silence, install the route in the default table, and report success.
    """
    return bool(_parse_driver_metadata(filename, file_data).get("supports_vrf", False))


def _inspect_package(filename: str, file_data: bytes) -> tuple[str, dict]:
    """Hash an uploaded package and read its driver_metadata.json, in one blocking call.

    Both steps are CPU work over up to DRIVER_MAX_SIZE_BYTES, and the archive read
    inflates compressed data, so the async callers run this through
    ``app.storage.run_on_storage_thread``, as they do every ``app.storage`` call, never
    on the event loop (issue #1327) and never on asyncio's default executor (issue
    #1416). An HTTPException from ``_parse_driver_metadata`` (the 422 size refusals)
    propagates through it unchanged.
    """
    return hashlib.sha256(file_data).hexdigest(), _parse_driver_metadata(filename, file_data)


# The 422 detail of an uploaded driver's file name holding a NUL character.
FILENAME_NUL_DETAIL = "Invalid file name: a NUL character is not allowed"


def _validate_filename(filename: str) -> None:
    lower = filename.lower()
    if not any(lower.endswith(ext) for ext in ALLOWED_EXTENSIONS):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid file type: must be one of {sorted(ALLOWED_EXTENSIONS)}",
        )
    # The filename becomes part of the storage key (f"{driver_id}/{filename}"), so
    # reject any path separators or traversal segments up front: a name like
    # "../../etc/x" would otherwise let the upload escape the driver storage root.
    # The storage layer also guards this, but failing here gives a clean 422.
    if "/" in filename or "\\" in filename or ".." in filename or filename.startswith("~"):
        raise HTTPException(
            status_code=422,
            detail="Invalid file name: path separators and traversal segments are not allowed",
        )
    # The name is stored (driver_packages.filename and storage_key, text columns
    # PostgreSQL refuses a NUL character in) and used as a path, which the operating
    # system refuses with one (issue #1764, INV-DRV-3).
    if "\x00" in filename:
        raise HTTPException(status_code=422, detail=FILENAME_NUL_DETAIL)


async def list_drivers(
    db: AsyncSession, skip: int = 0, limit: int = 50
) -> tuple[list[DriverPackage], int]:
    count_query = select(func.count()).select_from(DriverPackage)
    total = (await db.execute(count_query)).scalar() or 0

    result = await db.execute(
        select(DriverPackage).order_by(DriverPackage.name).offset(skip).limit(limit)
    )
    return list(result.scalars().all()), total


async def get_driver(db: AsyncSession, driver_id: uuid.UUID) -> DriverPackage:
    result = await db.execute(select(DriverPackage).where(DriverPackage.id == driver_id))
    package = result.scalar_one_or_none()
    if not package:
        raise HTTPException(status_code=404, detail="Driver package not found")
    return package


def _validate_connection_type(connection_type: str) -> None:
    if connection_type not in VALID_CONNECTION_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid connection_type: must be one of {sorted(VALID_CONNECTION_TYPES)}",
        )


async def create_driver(
    db: AsyncSession,
    name: str,
    description: str | None,
    connection_type: str,
    filename: str,
    file_data: bytes,
    username: str,
    max_size: int,
) -> DriverPackage:
    _validate_filename(filename)
    _validate_connection_type(connection_type)

    if len(file_data) > max_size:
        raise HTTPException(
            status_code=422,
            detail=f"File too large: max {max_size} bytes",
        )

    driver_id = uuid.uuid4()
    storage_key = f"{driver_id}/{filename}"
    sha256, metadata = await run_on_storage_thread(_inspect_package, filename, file_data)

    await run_on_storage_thread(upload_object, storage_key, file_data)

    package = DriverPackage(
        id=driver_id,
        name=name,
        description=description,
        connection_type=connection_type,
        filename=filename,
        storage_key=storage_key,
        size_bytes=len(file_data),
        sha256=sha256,
        uploaded_by=username,
        supports_dry_run=bool(metadata.get("supports_dry_run", False)),
        supports_vrf=bool(metadata.get("supports_vrf", False)),
    )
    db.add(package)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        try:
            await run_on_storage_thread(delete_object, storage_key)
        except Exception:
            pass
        # Only a unique violation (SQLSTATE 23505) is a taken name; any other refusal
        # propagates, its archive removed all the same (issue #1829).
        if sqlstate_of(exc) != UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409,
            detail=f"Driver with name '{name}' already exists",
        ) from exc
    # Read back: another request may have deleted the package (and its archive) since
    # the commit (issue #1829); the answer is then the unknown package's.
    stored = await read_committed(db, DriverPackage, driver_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Driver package not found")
    return stored


async def _assert_templates_allow_connection_type(
    db: AsyncSession, driver_id: uuid.UUID, connection_type: str
) -> None:
    """Refuse a connection-type change that breaks a template using the driver.

    The template-driver contract (template_service._validate_driver_connection_type)
    is checked when a template picks its driver; without this check a driver
    used by a device template could become a Hypervisor recipe, or a dynamic
    template's recipe stop being one, after the fact (issue #1018). The refusal
    is a 409 because the conflict is with other rows, as for a driver delete
    while templates reference it, and it reuses the create-time rule's words.
    """
    template_types = set(
        (
            await db.execute(
                select(DeviceTemplate.template_type)
                .where(DeviceTemplate.driver_id == driver_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    is_hypervisor = connection_type == ConnectionType.HYPERVISOR.value
    if is_hypervisor and "device" in template_types:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot change connection_type: device templates use this driver, "
                "and device templates cannot use a Hypervisor-type driver"
            ),
        )
    if not is_hypervisor and "dynamic" in template_types:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot change connection_type: dynamic templates use this driver, "
                "and dynamic templates require a Hypervisor-type driver"
            ),
        )


async def update_driver(
    db: AsyncSession,
    driver_id: uuid.UUID,
    name: str | None,
    description: str | None,
    connection_type: str | None = None,
    modified_by: uuid.UUID | None = None,
    description_set: bool = False,
) -> DriverPackage:
    package = await get_driver(db, driver_id)
    if modified_by is not None:
        package.modified_by = modified_by
    if name is not None:
        package.name = name
    # A description the body names is written, so an explicit null clears it
    # (issue #1654); description_set says the body named it. The NOT NULL name
    # and connection_type never arrive as a null (DriverUpdate refuses one).
    if description is not None or description_set:
        package.description = description
    if connection_type is not None:
        _validate_connection_type(connection_type)
        if connection_type != package.connection_type:
            await _assert_templates_allow_connection_type(db, driver_id, connection_type)
        package.connection_type = connection_type
    # The driver can be deleted by another request after the read above: the UPDATE
    # then changes no row, or the read-back finds none, and the answer is the
    # unknown driver's (issue #1829).
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Driver package not found")
    except IntegrityError as exc:
        await db.rollback()
        # Only a unique violation (SQLSTATE 23505) is a taken name; any other refusal
        # propagates (issue #1829).
        if sqlstate_of(exc) != UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409,
            detail=f"Driver with name '{name}' already exists",
        ) from exc
    stored = await read_committed(db, DriverPackage, driver_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Driver package not found")
    return stored


async def replace_driver_file(
    db: AsyncSession,
    driver_id: uuid.UUID,
    filename: str,
    file_data: bytes,
    username: str,
    max_size: int,
) -> DriverPackage:
    _validate_filename(filename)

    if len(file_data) > max_size:
        raise HTTPException(
            status_code=422,
            detail=f"File too large: max {max_size} bytes",
        )

    package = await get_driver(db, driver_id)
    read_key = package.storage_key

    # A key of its own for every replacement (issue #1811): the new archive never
    # overwrites the one the committed row names, even under the same file name, so
    # until the commit the row and its archive are left exactly as they were.
    storage_key = replacement_storage_key(driver_id, filename)
    # Read before anything is stored: a package refused for its size (issue #1180)
    # must leave the stored file and the row as they were.
    sha256, replacement_metadata = await run_on_storage_thread(
        _inspect_package, filename, file_data
    )

    await run_on_storage_thread(upload_object, storage_key, file_data)

    # A compare-and-swap on the key this request read (issue #1811): every column the
    # replace owns is written, always, and only while the row still names the archive
    # it was read with. Another replace committed in between (or a delete) matches no
    # row, so one row never mixes two uploads' key, hash, size, name, and flags.
    swap = (
        update(DriverPackage)
        .where(DriverPackage.id == driver_id, DriverPackage.storage_key == read_key)
        .values(
            filename=filename,
            storage_key=storage_key,
            size_bytes=len(file_data),
            sha256=sha256,
            uploaded_by=username,
            supports_dry_run=bool(replacement_metadata.get("supports_dry_run", False)),
            supports_vrf=bool(replacement_metadata.get("supports_vrf", False)),
        )
        .returning(DriverPackage.id)
        .execution_options(synchronize_session=False)
    )
    try:
        swapped = (await db.execute(swap)).scalar_one_or_none()
        if swapped is not None:
            # Within this transaction: the values this request wrote, not a later one's.
            await db.refresh(package)
    except Exception:
        # Nothing is committed before the commit below, so the row still names the
        # archive it was read with, and the new archive is removed again.
        await db.rollback()
        await _remove_archive(storage_key, driver_id, "a refused file replace")
        raise
    if swapped is None:
        await db.rollback()
        await _remove_archive(storage_key, driver_id, "a refused file replace")
        still_there = (
            await db.execute(select(DriverPackage.id).where(DriverPackage.id == driver_id))
        ).scalar_one_or_none()
        if still_there is None:
            raise HTTPException(status_code=404, detail="Driver package not found")
        raise HTTPException(status_code=409, detail=DRIVER_FILE_CHANGED_DETAIL)
    try:
        await db.commit()
    except (IntegrityError, DataError):
        # The database refused the commit, so the row still names the old archive:
        # the new one is removed again, as a refused upload's is (INV-DRV-20).
        await db.rollback()
        await _remove_archive(storage_key, driver_id, "a refused file replace")
        raise
    except Exception as exc:
        # A commit that failed any other way (a lost connection) may have committed,
        # so the new archive is kept, and logged so it can be found if it is an
        # orphan; the old one is kept too, since the row may still name it.
        _log_kept_archives(driver_id, "a file replace", exc)
        raise
    # Only now is the old archive unnamed (INV-DRV-12).
    await _remove_archive(read_key, driver_id, "a file replace")
    return package


# The 409 detail of a file replace whose row another request changed (another
# replace, by the key) after this one read it.
DRIVER_FILE_CHANGED_DETAIL = (
    "Driver file was replaced by another request during this upload; "
    "this file was not applied, upload it again"
)


def replacement_storage_key(driver_id: uuid.UUID, filename: str) -> str:
    """The storage key of a replacement archive: ``<driver id>/<32 hex>/<file name>``,
    whose 32 hex digits are a fresh random 128-bit value for every call, so it does
    not name an archive already stored, and the file's own path component is the
    file name alone, as an upload's is. An upload keeps ``<driver id>/<file name>``
    (``create_driver``); every reader takes the key from the row as written, so a row
    with either shape downloads, replaces, and deletes alike, with no migration. On
    local storage the ``<32 hex>`` directory belongs to this one archive, and
    ``app.storage.delete_object`` removes it with the archive."""
    return f"{driver_id}/{uuid.uuid4().hex}/{filename}"


async def _remove_archive(key: str, driver_id: uuid.UUID, after: str) -> None:
    """Remove an archive no committed row names; a storage failure leaves it stored
    as an orphan and is logged with the driver id and its class name only, never the
    key, the file name, or the storage's text (INV-DRV-12, INV-DRV-13)."""
    try:
        await run_on_storage_thread(delete_object, key)
    except Exception as exc:
        logger.warning(
            "Driver archive not removed after %s: %s (%s)",
            after,
            driver_id,
            type(exc).__name__,
            extra={"action": "driver_archive_orphaned", "driver_id": str(driver_id)},
        )


def _log_kept_archives(driver_id: uuid.UUID, during: str, exc: Exception) -> None:
    """A commit of unknown outcome keeps every archive the row may name; one of them
    may be an orphan, so the driver id and the error's class name are logged."""
    logger.warning(
        "Driver archives kept after %s whose commit failed: %s (%s)",
        during,
        driver_id,
        type(exc).__name__,
        extra={"action": "driver_archive_kept", "driver_id": str(driver_id)},
    )


async def download_driver(db: AsyncSession, driver_id: uuid.UUID) -> tuple[DriverPackage, bytes]:
    package = await get_driver(db, driver_id)
    # The row is read; the session gives its pooled connection back before the call
    # waits for a storage thread, so downloads held by a stalled store (any signed-in
    # user can start one) hold no database connection (issue #1416). close(), not
    # rollback(): the row's loaded columns stay readable after it.
    await db.close()
    data = await run_on_storage_thread(download_object, package.storage_key)
    return package, data


# The 409 detail of a driver delete while a template references the driver.
DRIVER_IN_USE_DETAIL = "Cannot delete driver: templates still reference it"


async def delete_driver(db: AsyncSession, driver_id: uuid.UUID) -> None:
    await get_driver(db, driver_id)

    # Check if any templates reference this driver
    count_result = await db.execute(
        select(func.count())
        .select_from(DeviceTemplate)
        .where(DeviceTemplate.driver_id == driver_id)
    )
    ref_count = count_result.scalar()
    if ref_count and ref_count > 0:
        raise HTTPException(status_code=409, detail=DRIVER_IN_USE_DETAIL)

    # The row goes first, the archive only after the commit (issue #1811), so a
    # commit that fails leaves the row and its archive together. The archive removed
    # is the one the row named when it was deleted (RETURNING), not the one read
    # above: a replace committed in between moved the row to another key.
    gone = (
        delete(DriverPackage)
        .where(DriverPackage.id == driver_id)
        .returning(DriverPackage.storage_key)
        .execution_options(synchronize_session=False)
    )
    try:
        deleted_key = (await db.execute(gone)).scalar_one_or_none()
    except IntegrityError as exc:
        # A template committed after the count above: the foreign key refuses the
        # delete, and the answer is the count check's. Only a foreign-key refusal
        # (SQLSTATE 23503) is "in use"; any other refusal propagates (issue #1829).
        await db.rollback()
        if sqlstate_of(exc) != FOREIGN_KEY_VIOLATION:
            raise
        raise HTTPException(status_code=409, detail=DRIVER_IN_USE_DETAIL) from exc
    if deleted_key is None:
        # Another delete committed after the read above.
        await db.rollback()
        raise HTTPException(status_code=404, detail="Driver package not found")
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if sqlstate_of(exc) != FOREIGN_KEY_VIOLATION:
            # Nothing was deleted: the row and its archive stay together.
            raise
        raise HTTPException(status_code=409, detail=DRIVER_IN_USE_DETAIL) from exc
    except Exception as exc:
        # The commit may have happened, so the archive is kept and logged.
        _log_kept_archives(driver_id, "a driver delete", exc)
        raise
    await _remove_archive(deleted_key, driver_id, "a driver delete")
