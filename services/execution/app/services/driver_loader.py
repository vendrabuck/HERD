"""Driver package loader: download, extract, validate, and cache driver packages."""

import asyncio
import gzip
import hashlib
import io
import json
import logging
import re
import shutil
import tarfile
import threading
import uuid
import zipfile
from pathlib import Path

import httpx
from herd_common.bounded_tar import (
    DRIVER_PACKAGE_CEILINGS,
    TAR_READ_LIMIT_TEXT,
    BoundedTarWalk,
    TarCeilingError,
    TarReadLimitError,
)
from herd_common.bounded_tar import MAX_TAR_READ_BYTES as MAX_TAR_READ_BYTES
from herd_common.device_config import (
    PUBLISHED_SCHEMA_MAX_BYTES,
    SCHEMA_TOO_LARGE,
    published_schema_text,
)
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than
from herd_common.read_transaction import end_read_transaction
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.driver_cache import DriverCache
from app.services.driver_structure import REQUIRED_METHODS as REQUIRED_METHODS
from app.services.driver_structure import DriverSourceError, driver_structure_errors
from app.services.driver_text import failure_told

# Capability declarations are opt-in and closed by default: a package whose
# driver_metadata.json is missing, unreadable, or silent on a flag declares
# nothing. `supports_vrf` (ADR 0014 addendum X-G, issue #755) is load-bearing
# here, because every shipped Layer 3 signature ends in `**_`: a driver that
# has not declared VRF support would silently swallow a `virtual_router`
# keyword, install the route in the default table, and report success.
DEFAULT_DRIVER_METADATA: dict = {"supports_dry_run": False, "supports_vrf": False}

logger = logging.getLogger(__name__)

# How deep a driver's published config schema may nest, the schema itself being level
# 1 (CFG-SCHEMA-14, issue #1905). The package validation report shows a published
# schema as present up to `recipe_result.REPORT_MAX_DEPTH` levels and within the
# structural bounds of a published schema (`published_schema_text`, CFG-SCHEMA-16),
# and leaves out any other (CFG-VAL-9); the load applies the same two checks, so it
# captures exactly the schemas that report shows. This is that depth bound, one level
# over a stored JSON object's, and
# `test_config_schema_depth.py` holds the two equal (recipe_result imports
# execution_service, which imports this module, so it cannot be imported here). The
# deepest schema HERD ships nests 7 levels (the Layer 3 registry entry), and the one
# shipped driver that publishes a schema (`frr_mgmt`) 4. A deeper schema is stored as
# none: the internal config-schema route answers the schema through pydantic's
# serializer, which refuses a value nested past 255 levels, so the route answered 500.
CONFIG_SCHEMA_MAX_DEPTH = JSON_OBJECT_MAX_DEPTH + 1


class DriverPackageError(Exception):
    """A driver package can never load as-is; retry cannot fix it.

    Raised for structural defects that are fixed for a given SHA256 and so
    reproduce identically on every redelivery: a structurally invalid archive
    (unsupported format, corrupt zip/tar, over the extraction ceilings), a
    missing driver.py, a driver.py that does not parse (any failure in
    driver_structure.PARSE_FAILURES, the parser's RecursionError and MemoryError
    included, issue #1178), a missing Driver class, an unknown connection type,
    or a Driver missing a method the connection type requires.
    Distinct from a download failure (inventory unreachable), which stays a
    transient RuntimeError. The dynamic-provisioning consumer maps this to a
    PermanentEventError so a broken recipe dead-letters on first delivery
    instead of NAK'ing through the full retry ladder (issue #279). Only what the
    load checks counts: the load parses driver.py and never imports it (issue
    #1114), so a recipe whose top-level code raises (an import of a missing
    module) loads, fails its first sandboxed call (login), and that event is
    NAK'd like any failed login and dead-lettered only when NATS_MAX_DELIVER
    deliveries are spent (``nats_dlq_exhausted``), not on its first delivery.

    Its text is the service's own. ``cause_class`` names the class of the exception that
    reading the archive raised; that exception is not chained, so a traceback of this
    error ends here (CFG-SBX-13).
    """

    def __init__(self, *args, cause_class: str | None = None):
        super().__init__(*args)
        self.cause_class = cause_class


# A SHA256 as inventory records it for a driver package (``hexdigest()``): exactly 64
# lowercase hexadecimal characters. Every value load_driver is given must have this
# shape before the cache is read, so a value that can never name a package (None, the
# callers' "unknown" fallback for a record without the key, an empty or truncated
# string) never loads and never matches a cache row.
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def is_sha256_hex(value: object) -> bool:
    """True when ``value`` is a str of exactly 64 lowercase hexadecimal characters."""
    return isinstance(value, str) and _SHA256_HEX.fullmatch(value) is not None


class DriverDigestInvalidError(RuntimeError):
    """The SHA256 a load was given is not 64 lowercase hexadecimal characters.

    Raised before the cache is read and before any download, so no cache row and no
    directory is touched. Transient like a download failure: the value comes from the
    device or template record the caller read, and the next attempt reads it again.
    The stored text is ``driver load failed: DriverDigestInvalidError``.
    """


class DriverDigestMismatchError(RuntimeError):
    """The downloaded archive does not hash to the SHA256 the load was given.

    Raised after the download and before extraction, so nothing is extracted, no
    cache row is written, and an existing entry for another SHA256 stays as it was.
    Transient: a driver file replaced between the caller's read of the record and the
    download is the ordinary cause, and the next attempt reads the record again and
    carries the new SHA256. The stored text is
    ``driver load failed: DriverDigestMismatchError``.
    """


def is_permanent_load_failure(exc: BaseException) -> bool:
    """True when a ``load_driver`` failure can never succeed on a retry (issue #1002).

    The one classifier for load failures. Only a ``DriverPackageError`` is
    permanent: the package is broken for its SHA256 and reproduces identically.
    Everything else ``load_driver`` can raise (the download ``RuntimeError`` when
    inventory or package storage is unreachable, the ``DriverDigestInvalidError`` and
    ``DriverDigestMismatchError`` RuntimeErrors, a cache-table read error) is
    transient, and a caller must leave the work retryable.
    """
    return isinstance(exc, DriverPackageError)


def load_failure_class(exc: BaseException) -> str:
    """The class a ``load_driver`` failure is told by: the one a DriverPackageError names
    (``cause_class``), else the chained cause's (the download's httpx error), else the
    exception's own."""
    named = getattr(exc, "cause_class", None)
    return named or type(exc.__cause__ or exc).__name__


def driver_load_failure_text(exc: BaseException) -> str:
    """The fixed, sanitized text stored for a ``load_driver`` failure (issues #840, #887).

    ``driver load failed: <ClassName>``, the class being ``load_failure_class``'s. Never
    ``str(exc)``: a row or an API response carries only this HERD-authored text.
    """
    return f"driver load failed: {load_failure_class(exc)}"


async def get_cached_driver(
    db: AsyncSession,
    driver_id: uuid.UUID,
    expected_sha256: str,
) -> str | None:
    """Return the local path if the driver is cached with matching sha256, else None.

    A row for another SHA256 is a miss and is left exactly as it is, directory
    included: only a load of the expected version that succeeds replaces it
    (``_record_cache_row``), so a download that fails or does not hash to the expected
    value leaves the entry a device whose template still names that version keeps
    using. A row for this SHA256 whose directory is gone is deleted.
    """
    result = await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    cache_entry = result.scalar_one_or_none()
    if cache_entry is None:
        return None
    if cache_entry.sha256 != expected_sha256:
        return None
    # Verify the path still exists on disk
    if not Path(cache_entry.local_path).exists():
        await db.delete(cache_entry)
        await db.commit()
        return None
    return cache_entry.local_path


# The total time one driver package download may take, connect to last byte (issue
# #1498). httpx applies its own 30 second timeout per phase (connect, each read, write,
# pool), so a response that delivers a byte at least every 30 seconds never trips it,
# and the consumer, which handles one message at a time, would wait on it without
# bound. A constant by decision, beside the per-phase literal it bounds, not a setting.
DRIVER_DOWNLOAD_DEADLINE_SECONDS = 120.0


async def download_driver_package(driver_id: uuid.UUID) -> bytes:
    """Download driver package from the inventory service.

    The whole download, the client's setup and teardown included, runs under
    DRIVER_DOWNLOAD_DEADLINE_SECONDS; past it the request is cancelled, the client
    is closed, and this raises ``TimeoutError``, which load_driver turns into the
    same transient ``RuntimeError`` as any other download failure (row text
    ``driver load failed: TimeoutError``). The body is read into memory, so a
    download cut off at the deadline leaves nothing on disk.
    """
    url = f"{settings.inventory_service_url}/drivers/{driver_id}/internal-download"
    try:
        async with asyncio.timeout(DRIVER_DOWNLOAD_DEADLINE_SECONDS):
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    url,
                    headers={"X-Internal-Token": settings.internal_api_token},
                    timeout=30.0,
                )
                resp.raise_for_status()
                return resp.content
    except TimeoutError as exc:
        # The deadline's own TimeoutError has no message; this one names the bound
        # for the log line load_driver writes. The class name, which is all a row
        # or a response ever carries, is unchanged.
        raise TimeoutError(
            f"no complete download within {DRIVER_DOWNLOAD_DEADLINE_SECONDS:g} seconds"
        ) from exc


# Fixed ceilings on what extracting one driver package may write (issue #1115). The
# upload is capped compressed (inventory's DRIVER_MAX_SIZE_BYTES), but a highly
# compressible archive under that cap could still expand to fill the driver cache
# volume every load shares. Real packages are a few files and kilobytes. Constants by
# decision, not settings. The entry ceiling is herd_common's DRIVER_PACKAGE_CEILINGS
# entry ceiling, the one inventory's upload walks with; MAX_EXTRACTED_BYTES bounds the
# members' declared sizes, and the walk's own stream ceiling, the same value, bounds the
# decompressed tar stream with its headers and padding (issue #1649).
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = DRIVER_PACKAGE_CEILINGS.entries
# MAX_TAR_READ_BYTES, the largest tar header record and the largest single read the
# tar reader may make from the decompressed stream (issues #1179 and #1279), lives in
# herd_common.bounded_tar since #1180, which shares it with inventory's driver upload;
# it is re-exported from this module above.
# How a tar refusal's text ends. The check pass refuses before anything is written. The
# extraction pass reads the same bytes in the same order unless tarfile reads ahead
# during a link lookup (a hard or symbolic link that cannot be made on disk) and then
# seeks back, so only such an archive can be refused there, after files were written;
# that text claims nothing about what is on disk (load_driver and the package validator
# each remove the directory after a failure).
_CHECK_PASS_ENDING = "nothing was extracted"
_EXTRACTION_PASS_ENDING = "extraction stopped"
# The refusal text for a tar header record over MAX_TAR_READ_BYTES, from the check pass:
TAR_READ_REFUSAL = f"Driver package has a {TAR_READ_LIMIT_TEXT}; {_CHECK_PASS_ENDING}"
# The refusal text for a member whose declared size is negative, from a pax ``size``
# record or a base-256 size field (tarfile hands one over only on a member that is not
# a regular file, and reads a regular member with one as the end of the archive):
NEGATIVE_SIZE_REFUSAL = (
    "Driver package has a member with a negative size, which is not supported; "
    f"{_CHECK_PASS_ENDING}"
)


class PackageLimitError(ValueError):
    """A driver archive is past one of the extraction ceilings.

    The message is HERD-authored and names the ceiling that was exceeded. load_driver
    turns it into a DriverPackageError like any other extraction failure, so the row
    text is ``driver load failed: PackageLimitError``.
    """


def extraction_failure_told(exc: Exception) -> str:
    """An ``extract_driver_package`` failure as a log line holds it: a PackageLimitError's
    text, which the service writes, and any other exception's class and length."""
    if isinstance(exc, PackageLimitError):
        return f"{type(exc).__name__}: {exc}"
    return failure_told(exc)


def _check_archive_limits(entries: int, total_bytes: int) -> None:
    if entries > MAX_ARCHIVE_ENTRIES:
        raise PackageLimitError(
            f"Driver package has more than {MAX_ARCHIVE_ENTRIES} entries; nothing was extracted"
        )
    if total_bytes > MAX_EXTRACTED_BYTES:
        raise PackageLimitError(
            f"Driver package declares more than {MAX_EXTRACTED_BYTES} bytes uncompressed; "
            "nothing was extracted"
        )


def _walk_tar(raw: gzip.GzipFile) -> BoundedTarWalk:
    try:
        return BoundedTarWalk(raw, DRIVER_PACKAGE_CEILINGS)
    except OSError as exc:
        # What tarfile.open(mode="r:gz") raises for a stream that is not gzip.
        raise tarfile.ReadError("not a gzip file") from exc


def _tar_refusal(exc: TarReadLimitError | TarCeilingError, ending: str) -> PackageLimitError:
    """The PackageLimitError for a refusal by the tar walk, its text ending `ending`."""
    if isinstance(exc, TarReadLimitError):
        return PackageLimitError(f"Driver package has a {TAR_READ_LIMIT_TEXT}; {ending}")
    return PackageLimitError(f"Driver package has {exc}; {ending}")


def _extract_tar_gz(package_bytes: bytes, dest_dir: Path) -> None:
    """The tar branch of extract_driver_package; see its docstring for the rules."""
    # The check: the whole archive under the ceilings, nothing written. The walk counts
    # entries against DRIVER_PACKAGE_CEILINGS; _check_archive_limits counts them again
    # against MAX_ARCHIVE_ENTRIES, the same value, and sums the declared sizes, none of
    # which may be negative.
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(package_bytes), mode="rb") as raw:
            with _walk_tar(raw) as walk:
                total_bytes = 0
                for member in walk:
                    if member.size < 0:
                        raise PackageLimitError(NEGATIVE_SIZE_REFUSAL)
                    total_bytes += member.size
                    _check_archive_limits(walk.entries, total_bytes)
    except (TarReadLimitError, TarCeilingError) as exc:
        raise _tar_refusal(exc, _CHECK_PASS_ENDING) from exc
    # The extraction: the same walk again, one member at a time.
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(package_bytes), mode="rb") as raw:
            with _walk_tar(raw) as walk:
                walk.tar.extractall(dest_dir, members=walk, filter="data")
    except (TarReadLimitError, TarCeilingError) as exc:
        raise _tar_refusal(exc, _EXTRACTION_PASS_ENDING) from exc


def extract_driver_package(package_bytes: bytes, filename: str, dest_dir: Path) -> None:
    """Extract a .zip or .tar.gz driver package into dest_dir.

    The archive's entry count and declared uncompressed total are checked against
    MAX_ARCHIVE_ENTRIES and MAX_EXTRACTED_BYTES before anything is written, dest_dir
    included (issue #1115). A declared size also bounds what extraction writes: zipfile
    reads no more than an entry's ``file_size`` and tarfile writes exactly a member's
    ``size``.

    A tar is walked through ``herd_common.bounded_tar.BoundedTarWalk``, which opens
    it through ``open_bounded_tar``: a pax or GNU long-name header declaring more than
    MAX_TAR_READ_BYTES is refused at its header block, before its record is read into
    memory, and no single read from the decompressed stream exceeds that bound; either
    refusal from the check pass is raised here as ``PackageLimitError`` with
    TAR_READ_REFUSAL (issues #1179 and #1279). The walk also refuses, under
    ``DRIVER_PACKAGE_CEILINGS``, the member after the entry ceiling (10,000,
    MAX_ARCHIVE_ENTRIES), more than 104,857,600 bytes of decompressed stream (headers,
    extended headers, data, and padding, a backward seek counted as reading again from
    the start), more than MAX_TAR_READ_BYTES of extended headers in front of one
    member, more than 4,096 bytes of pax global headers, a member after a pax global
    header that sets a member size, and a sparse member; each, from the check pass, is
    raised here as ``PackageLimitError`` ``Driver package has <the walk's text>;
    nothing was extracted`` (issue #1649). The check pass also refuses a member whose
    declared size is negative, with NEGATIVE_SIZE_REFUSAL.

    The check walks the whole archive first, writing nothing, and stops at the first
    header, read, or seek past a ceiling; skipping over member data still decompresses
    it in small chunks. Extraction then walks the stream a second time from the start,
    through the same ceilings, and hands the walk to ``extractall``. Each walk holds one
    member at a time, except the members tarfile reads ahead during a link lookup (a
    hard or symbolic link that cannot be made on disk; at most the entry ceiling, which
    the check pass has counted) and the directory members ``extractall`` keeps until it
    sets their attributes at the end (at most the entry ceiling). After a hard link
    lookup the extraction fails. After a symbolic link lookup it goes on, whether or not
    the lookup finds the link's target (when it does, tarfile extracts the target in the
    link's place), and extracting the data of the members read ahead seeks back to it,
    which the stream ceiling counts as reading again from the start. So the extraction
    pass can be refused at the stream ceiling when the check pass was under it, after
    files were written; a refusal in the extraction pass is raised here as
    ``PackageLimitError`` ``Driver package has <the walk's text>; extraction stopped``,
    and dest_dir is left to the caller (load_driver and the package validator each
    remove it after a failure). The work is synchronous, and load_driver calls it on
    the event loop (a limit: each walk decompresses at most the stream ceiling, plus
    the gzip layer's read-ahead, so up to about twice the stream ceiling of gunzip per
    cache miss blocks the loop).
    """
    if filename.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(package_bytes)) as zf:
            infos = zf.infolist()
            _check_archive_limits(len(infos), sum(info.file_size for info in infos))
            dest_dir.mkdir(parents=True, exist_ok=True)
            zf.extractall(dest_dir)
    elif filename.endswith(".tar.gz") or filename.endswith(".tgz"):
        _extract_tar_gz(package_bytes, dest_dir)
    else:
        raise ValueError(f"Unsupported package format: {filename}")


def validate_driver(driver_dir: Path, connection_type: str) -> list[str]:
    """Validate that the driver has driver.py with the required Driver class and methods.

    Checked by parsing driver.py, never by importing it, through the one structural
    check the package validator also uses (``driver_structure_errors``, issue #1114):
    driver package code runs only inside the driver sandbox. Returns a list of
    validation errors (empty if valid).
    """
    try:
        return driver_structure_errors(driver_dir, connection_type)
    except DriverSourceError as exc:
        cause = exc.__cause__
        # Only the class name is kept in the errors list, which load_driver folds into
        # a DriverPackageError that is stored on the run row (issues #840, #870). The
        # log line holds the class, the line number, and the message's length.
        logger.error(
            "Failed to parse driver.py at %s (%s)", driver_dir / "driver.py", failure_told(cause)
        )
        return [f"Failed to load driver.py: {type(cause).__name__}"]


def read_driver_metadata(driver_dir: Path) -> dict:
    """Read driver_metadata.json from the package root.

    Returns DEFAULT_DRIVER_METADATA if the file is missing or malformed.
    The contract is opt-in: drivers must explicitly declare
    `supports_dry_run: true` to be eligible for AI-initiated dry-run apply
    scheduling. See docs/DRIVERS.md.

    Malformed covers every way the file can fail to read as JSON (issue #1189):
    an OSError, text that is not UTF-8 (UnicodeDecodeError) or not JSON
    (JSONDecodeError), both ValueErrors, and nesting deep enough that json.load
    raises RecursionError. None of these may escape: load_driver would re-raise
    it, and is_permanent_load_failure classes anything but DriverPackageError as
    transient, so a package that can never change would be retried forever. The
    warning names the exception class only.
    """
    metadata_path = driver_dir / "driver_metadata.json"
    if not metadata_path.exists():
        return dict(DEFAULT_DRIVER_METADATA)
    try:
        with metadata_path.open(encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            logger.warning("driver_metadata.json is not an object: %s", metadata_path)
            return dict(DEFAULT_DRIVER_METADATA)
        return data
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning(
            "Failed to read driver_metadata.json at %s: %s", metadata_path, type(exc).__name__
        )
        return dict(DEFAULT_DRIVER_METADATA)


def extract_config_schema_json(driver_dir: Path, *, driver_id: uuid.UUID) -> str | None:
    """Extract the driver-published config schema and return it JSON-encoded.

    Synchronous: it waits on the sandbox's driver child (and, with
    ALLOW_DRIVER_PIP_INSTALL on, a ``pip install`` before it), so load_driver runs
    it on a worker thread through _SchemaExtraction, never on the event loop
    (issue #1498).

    Runs the `__config_schema__` sentinel in the sandbox (which reads
    Driver.config_schema() on the class object, never instantiating it). Returns
    the JSON-encoded schema dict, or None when the driver published no schema,
    returned a non-dict, returned a dict nested deeper than CONFIG_SCHEMA_MAX_DEPTH
    levels (one WARNING naming `driver_id`, never the schema, CFG-SCHEMA-14), returned
    a dict past a structural bound of a published schema (`published_schema_text`:
    one WARNING naming `driver_id` and the bound's fixed text, never the schema,
    CFG-SCHEMA-16), or the extraction failed/timed out. This is fail-open
    by design: a broken config_schema() must never block a driver load; the
    validation path falls back to the registry. See issue #23.

    The subprocess keeps driver code out of this process: `validate_driver`
    checks the package by parsing driver.py, never importing it (issue #1114),
    so this sandboxed call is the first time any of the package's code runs on
    the load path. It also bounds the config_schema() call itself: it runs with
    resource limits and a timeout, so a runaway config_schema() cannot hang the
    execution service.
    """
    # Imported lazily so unit tests that exercise extract/validate without the
    # sandbox do not pull in the subprocess machinery at import time.
    from app.services.driver_sandbox import extract_config_schema

    try:
        result = extract_config_schema(str(driver_dir))
    except Exception as exc:  # defensive: the wrapper should not raise
        logger.warning("Config-schema extraction raised for %s: %s", driver_dir, exc)
        return None
    if not result.get("success"):
        logger.warning(
            "Config-schema extraction failed for %s: %s",
            driver_dir,
            result.get("error"),
        )
        return None
    output = result.get("output") or {}
    # has_schema signals that config_schema() exists and returned a dict.
    if not output.get("has_schema"):
        return None
    schema = output.get("schema")
    if not isinstance(schema, dict):
        logger.warning(
            "Driver at %s published a non-dict config schema (%s); ignoring",
            driver_dir,
            type(schema).__name__,
        )
        return None
    if nested_deeper_than(schema, CONFIG_SCHEMA_MAX_DEPTH):
        logger.warning(
            "Driver %s published a config schema nested deeper than %d levels; stored no schema",
            driver_id,
            CONFIG_SCHEMA_MAX_DEPTH,
            extra={"action": "driver_config_schema_too_deep", "driver_id": str(driver_id)},
        )
        return None
    text, problem = published_schema_text(schema)
    if problem is not None:
        logger.warning(
            "Driver %s published a config schema past a published schema's bounds (%s); "
            "stored no schema",
            driver_id,
            problem,
            extra={"action": "driver_config_schema_too_large", "driver_id": str(driver_id)},
        )
        return None
    return text


class _SchemaExtraction:
    """One config-schema extraction on a worker thread, and who removes its directory.

    load_driver awaits the extraction through ``asyncio.to_thread`` (issue #1498),
    and a cancelled coroutine cannot stop the thread. The sandbox may still be
    using the attempt's directory then, and with ALLOW_DRIVER_PIP_INSTALL on it
    writes ``_deps`` into it, so removing the directory at once could leave a
    recreated ``_deps`` tree that nothing ever removes. Exactly one side removes
    it instead, decided under a lock from two facts: the worker's state (not
    started, running, done) and whether the coroutine abandoned the extraction.

    - ``abandon`` (the coroutine, on any exception out of the await) removes the
      directory unless the worker is running; a running worker removes it when it
      finishes.
    - ``run`` (the worker) skips the extraction when it starts after an abandon
      (a queued job whose cancellation did not reach the executor), and removes
      the directory when it finishes after one.

    Each side reads the other's fact and records its own under the one lock, so
    the two decisions exclude each other and exactly one side removes the
    directory. A completed, unabandoned extraction removes nothing: the directory
    then belongs to load_driver.
    """

    _NOT_STARTED = "not_started"
    _RUNNING = "running"
    _DONE = "done"

    def __init__(self, driver_dir: Path, driver_id: uuid.UUID) -> None:
        self._dir = driver_dir
        self._driver_id = driver_id
        self._lock = threading.Lock()
        self._state = self._NOT_STARTED
        self._abandoned = False

    def run(self) -> str | None:
        with self._lock:
            if self._abandoned:
                return None
            self._state = self._RUNNING
        try:
            return extract_config_schema_json(self._dir, driver_id=self._driver_id)
        finally:
            with self._lock:
                self._state = self._DONE
                remove = self._abandoned
            if remove:
                shutil.rmtree(self._dir, ignore_errors=True)

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            remove = self._state != self._RUNNING
        if remove:
            shutil.rmtree(self._dir, ignore_errors=True)

    async def result(self) -> str | None:
        """Run the extraction on a worker thread and return its result.

        Any exception out of the await (a cancellation, an exception the
        extraction raised, an executor that refused the job) abandons the
        extraction, so the directory is removed by whichever side is last to
        touch it, and is re-raised unchanged.
        """
        try:
            return await asyncio.to_thread(self.run)
        except BaseException:
            self.abandon()
            raise


async def get_driver_config_schema(db: AsyncSession, driver_id: uuid.UUID) -> dict | None:
    """Return the cached driver-published config schema for a driver_id, or None.

    Reads `DriverCache.config_schema_json`. Returns None if the driver is not
    cached, published no schema, or the cached value is malformed. Callers that
    need the freshest schema must call `load_driver` first (which populates the
    cache as a side effect). None signals "no published schema; use the
    registry".

    A row captured before CONFIG_SCHEMA_MAX_DEPTH existed can hold a schema nested
    deeper, and a row can hold one too deep for the JSON reader itself (which raises
    `RecursionError`): either is read as None, with one WARNING naming the driver by
    id and nothing of the schema (CFG-SCHEMA-14), so the config-schema route answers
    `has_schema` false and a configure validates against the registry. A row past a
    structural bound of a published schema (a text longer than
    PUBLISHED_SCHEMA_MAX_BYTES, refused before it is parsed, or a parsed schema
    `published_schema_text` refuses) is read as None the same way, with one WARNING
    naming the driver by id and the bound's fixed text (CFG-SCHEMA-16). The row is
    left as it is.
    """
    result = await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    entry = result.scalar_one_or_none()
    if entry is None or not entry.config_schema_json:
        return None
    if len(entry.config_schema_json) > PUBLISHED_SCHEMA_MAX_BYTES:
        # A row holds the schema as `json.dumps` wrote it at capture, so its length is
        # the schema's size: past the bound, it is refused before it is parsed.
        return _stored_schema_past_a_bound(driver_id, SCHEMA_TOO_LARGE)
    try:
        data = json.loads(entry.config_schema_json)
    except json.JSONDecodeError:
        return None
    except RecursionError:
        data = None
        too_deep = True
    else:
        too_deep = nested_deeper_than(data, CONFIG_SCHEMA_MAX_DEPTH)
    if too_deep:
        logger.warning(
            "Driver %s has a stored config schema nested deeper than %d levels; read as no schema",
            driver_id,
            CONFIG_SCHEMA_MAX_DEPTH,
            extra={"action": "stored_driver_config_schema_too_deep", "driver_id": str(driver_id)},
        )
        return None
    if not isinstance(data, dict):
        return None
    _, problem = published_schema_text(data)
    if problem is not None:
        return _stored_schema_past_a_bound(driver_id, problem)
    return data


def _stored_schema_past_a_bound(driver_id: uuid.UUID, problem: str) -> None:
    logger.warning(
        "Driver %s has a stored config schema past a published schema's bounds (%s); "
        "read as no schema",
        driver_id,
        problem,
        extra={"action": "stored_driver_config_schema_too_large", "driver_id": str(driver_id)},
    )


async def get_driver_metadata(db: AsyncSession, driver_id: uuid.UUID) -> dict:
    """Return the cached driver_metadata.json for a driver_id.

    Reads `DriverCache.metadata_json`. Returns DEFAULT_DRIVER_METADATA if the
    driver is not yet cached or the cached row has no metadata column set.
    Callers that need the freshest metadata must call `load_driver` first
    (which populates the cache as a side effect).
    """
    result = await db.execute(select(DriverCache).where(DriverCache.driver_id == driver_id))
    entry = result.scalar_one_or_none()
    if entry is None or not entry.metadata_json:
        return dict(DEFAULT_DRIVER_METADATA)
    try:
        data = json.loads(entry.metadata_json)
        if not isinstance(data, dict):
            return dict(DEFAULT_DRIVER_METADATA)
        return data
    except json.JSONDecodeError:
        return dict(DEFAULT_DRIVER_METADATA)


async def load_driver(
    db: AsyncSession,
    driver_id: uuid.UUID,
    driver_sha256: str,
    driver_filename: str,
    connection_type: str,
) -> str:
    """Load a driver package: check cache, download if needed, extract, validate, cache.

    A cache entry is used only for the version its SHA256 names: it is served only to
    a load given that SHA256, and recorded only for downloaded bytes whose SHA256
    equals it, checked before anything is extracted. A hit does not read the entry's
    directory from disk again.

    Returns the local path to the extracted driver directory.
    Raises DriverDigestInvalidError when ``driver_sha256`` is not 64 lowercase
    hexadecimal characters (before the cache is read), RuntimeError on a download
    failure (transient: inventory unreachable, or the download still incomplete at
    DRIVER_DOWNLOAD_DEADLINE_SECONDS), DriverDigestMismatchError when the downloaded
    bytes do not hash to ``driver_sha256`` (transient), DriverPackageError on a
    structurally invalid archive or a validation failure (permanent: the package can
    never load as-is). An exception out of the config-schema extraction, a
    cancellation included, reaches the caller unchanged once _SchemaExtraction has
    settled who removes the directory.
    """
    if not is_sha256_hex(driver_sha256):
        # The value comes from the record the caller read and could be any text, so
        # only its type is logged.
        logger.error(
            "Driver %s load refused: the SHA256 given (%s) is not 64 lowercase "
            "hexadecimal characters",
            driver_id,
            type(driver_sha256).__name__,
        )
        raise DriverDigestInvalidError(
            f"Driver {driver_id} load refused: the SHA256 given is not 64 lowercase "
            "hexadecimal characters"
        )

    # Check cache first
    cached_path = await get_cached_driver(db, driver_id, driver_sha256)
    if cached_path:
        logger.info("Driver cache hit", extra={"driver_id": str(driver_id)})
        return cached_path

    # The cache read is over: a download, and the child that asks the driver for its config
    # schema, hold no pooled connection (issue #2386, CFG-EXEC-24).
    await end_read_transaction(db)
    logger.info("Driver cache miss, downloading", extra={"driver_id": str(driver_id)})

    # Download
    try:
        package_bytes = await download_driver_package(driver_id)
    except Exception as e:
        # e is a foreign (httpx) exception and can carry the inventory service's
        # internal URL; only the class name is kept in the raised message, which
        # run_driver_action stores verbatim on the run row (issue #870). The full
        # text goes in the log MESSAGE, not `extra`: the text is foreign and may carry a secret or
        # internal URL inside a value, which JSONFormatter's key-name redaction
        # cannot see.
        logger.error("Failed to download driver %s: %s", driver_id, e)
        raise RuntimeError(f"Failed to download driver {driver_id}: {type(e).__name__}") from e

    # The bytes held in memory are the bytes extracted, cached, and run, so they are
    # hashed here, before anything is written: the download carries no hash, and the
    # driver file may have been replaced between the caller's read of the record and
    # this download. The digest is not secret (inventory returns it in every device
    # and template read), so a plain comparison is used.
    downloaded_sha256 = hashlib.sha256(package_bytes).hexdigest()
    if downloaded_sha256 != driver_sha256:
        # Only the digest computed here is logged. The expected one comes from the
        # caller's device or template record, which the code scanner treats as
        # sensitive by its source; an operator reads it from that record.
        logger.error(
            "Downloaded package for driver %s has SHA256 %s, which is not the SHA256 "
            "its record names; nothing was extracted or cached",
            driver_id,
            downloaded_sha256,
        )
        raise DriverDigestMismatchError(
            f"Downloaded package for driver {driver_id} does not hash to the expected "
            "SHA256; nothing was extracted or cached"
        )

    # Extract into a directory of this attempt's own (issue #1097). Two first
    # loads of one driver used to extract into the same <cache>/<driver id>
    # directory at once, so one could read a half-written tree or remove the
    # other's files on a validation failure. A per-attempt directory is never
    # shared, and only the cache row (written below, after validation) makes it
    # visible to a later load. A sibling of the legacy <cache>/<driver id> path,
    # never a child, so removing a stale legacy directory cannot remove it.
    dest_dir = Path(settings.driver_cache_path) / f"{driver_id}-{uuid.uuid4().hex}"
    refused: str | None = None
    try:
        extract_driver_package(package_bytes, driver_filename, dest_dir)
    except Exception as e:
        # The archive reader's exception (zipfile, tarfile, OSError) goes no further: its
        # class is kept, and the error is raised after this block, so that neither it nor a
        # logged traceback of it holds the reader's message (CFG-SBX-13).
        logger.error("Failed to extract driver %s (%s)", driver_id, extraction_failure_told(e))
        shutil.rmtree(dest_dir, ignore_errors=True)
        refused = type(e).__name__
    if refused is not None:
        raise DriverPackageError(
            f"Failed to extract driver {driver_id}: {refused}", cause_class=refused
        )

    # Until the cache row names it, nothing else will ever remove this attempt's
    # directory, so any failure while the package is checked removes it here: a
    # check that returns errors, and one that raises (issue #1178). A raise is
    # re-raised unchanged, so its transient or permanent class is kept.
    try:
        # Validate
        errors = validate_driver(dest_dir, connection_type)
        if errors:
            raise DriverPackageError(f"Driver validation failed: {'; '.join(errors)}")

        # Capture driver_metadata.json (opt-in capability declaration). Default-shape
        # if missing so the cache always reflects "we looked and this is what we saw".
        metadata = read_driver_metadata(dest_dir)
        metadata_json = json.dumps(metadata)
    except BaseException:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise

    # Capture the driver-published config schema (issue #23). Fail-open: a driver
    # that omits config_schema(), ships a broken one, or times out yields None and
    # we degrade to the registry at validation time. The extraction waits on a
    # sandbox subprocess, so it runs on a worker thread (issue #1498); on any
    # exception, a cancellation included, _SchemaExtraction removes the directory
    # once the worker is done with it, and the exception reaches the caller
    # unchanged.
    config_schema_json = await _SchemaExtraction(dest_dir, driver_id).result()

    # Record the cache row (issue #1097): a real insert-or-nothing on the unique
    # driver_id, then a re-read, so a concurrent first load of the same driver
    # never fails on the unique constraint; a row for another version is replaced
    # by a compare-and-swap (issue #1821). A load that finds the row holding its own
    # package adopts it and discards its own extraction.
    local_path = await _record_cache_row(
        db,
        driver_id=driver_id,
        driver_sha256=driver_sha256,
        dest_dir=dest_dir,
        metadata_json=metadata_json,
        config_schema_json=config_schema_json,
    )

    logger.info(
        "Driver loaded and cached",
        extra={"driver_id": str(driver_id), "path": local_path},
    )
    return local_path


def _insert_cache_row_if_absent(dialect_name: str, values: dict):
    """INSERT ... ON CONFLICT (driver_id) DO NOTHING for the session's dialect."""
    insert = pg_insert if dialect_name == "postgresql" else sqlite_insert
    return insert(DriverCache).values(**values).on_conflict_do_nothing(index_elements=["driver_id"])


async def _read_cache_row(db: AsyncSession, driver_id: uuid.UUID) -> DriverCache | None:
    # populate_existing: a row this session already holds in its identity map
    # would otherwise come back with the attributes it had before a concurrent
    # writer's commit.
    result = await db.execute(
        select(DriverCache)
        .where(DriverCache.driver_id == driver_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


# How many times _record_cache_row reads the cache row and tries to write it before it
# serves its extraction unrecorded (CFG-LOAD-5). Each try that fails does so because
# another load changed or deleted the row between this load's read and its write.
CACHE_ROW_WRITE_ATTEMPTS = 3


async def _record_cache_row(
    db: AsyncSession,
    *,
    driver_id: uuid.UUID,
    driver_sha256: str,
    dest_dir: Path,
    metadata_json: str,
    config_schema_json: str | None,
) -> str:
    """Write the driver's cache row for a freshly extracted package; return the
    directory the caller should load from.

    Each try reads the row and then:

    - No row: insert ours with ON CONFLICT DO NOTHING, commit, and re-read. When
      the re-read row is ours, we won; when another load's insert won, the row it
      wrote is judged below; when the row is gone again, the next try starts over.
    - A row for the SAME sha256 whose directory exists (a concurrent load recorded
      this version first): adopt it and remove our own extraction, so one directory
      serves the package.
    - Any other row (a different sha256, or a directory that is gone): replace it
      with ONE compare-and-swap UPDATE on the row id and the sha256 and local_path
      this try read, writing all four columns, so the row always holds one version's
      sha256, directory, metadata, and config schema together. One row updated:
      commit, then remove the replaced directory (never before the commit) and serve
      ours. None updated (another load changed the row after our read): the next try
      reads the row as it is now, adopting it when it now holds this version.

    After CACHE_ROW_WRITE_ATTEMPTS tries that each found the row changed, our
    extraction is served for this call without being recorded. No row names that
    directory, so no later load removes it, and it cannot be removed here: the caller
    runs the driver from it after this returns, and the loader is not told when that
    ends. It stays under the cache path until it is removed by hand. Any exception
    (a failed commit, a cancellation) removes our extraction and leaves the replaced
    directory in place.
    """
    ours = str(dest_dir)
    try:
        for _ in range(CACHE_ROW_WRITE_ATTEMPTS):
            existing = await _read_cache_row(db, driver_id)
            if existing is None:
                await db.execute(
                    _insert_cache_row_if_absent(
                        db.get_bind().dialect.name,
                        {
                            "id": uuid.uuid4(),
                            "driver_id": driver_id,
                            "sha256": driver_sha256,
                            "local_path": ours,
                            "metadata_json": metadata_json,
                            "config_schema_json": config_schema_json,
                        },
                    )
                )
                await db.commit()
                existing = await _read_cache_row(db, driver_id)
                if existing is None:
                    # Another load's insert won and the row was deleted since
                    # (get_cached_driver deletes a row whose directory is gone).
                    continue
                if existing.local_path == ours:
                    return ours

            if existing.sha256 == driver_sha256 and Path(existing.local_path).exists():
                logger.info(
                    "Driver cache row written by a concurrent load; adopting it",
                    extra={"driver_id": str(driver_id), "path": existing.local_path},
                )
                shutil.rmtree(dest_dir, ignore_errors=True)
                return existing.local_path

            replaced_path = existing.local_path
            swapped = await db.execute(
                update(DriverCache)
                .where(
                    DriverCache.id == existing.id,
                    DriverCache.sha256 == existing.sha256,
                    DriverCache.local_path == replaced_path,
                )
                .values(
                    sha256=driver_sha256,
                    local_path=ours,
                    metadata_json=metadata_json,
                    config_schema_json=config_schema_json,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if swapped.rowcount == 1:
                if replaced_path != ours:
                    # The replaced directory held another package (or is already
                    # gone). This is the only place an entry for another SHA256 is
                    # removed: after a load of the expected version has succeeded
                    # and its row is committed.
                    shutil.rmtree(replaced_path, ignore_errors=True)
                return ours
    except BaseException:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise

    logger.warning(
        "Driver cache row changed by concurrent loads on every one of %d tries; "
        "serving this load's directory unrecorded",
        CACHE_ROW_WRITE_ATTEMPTS,
        extra={"driver_id": str(driver_id), "path": ours},
    )
    return ours
