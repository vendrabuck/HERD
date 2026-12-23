import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile, status
from herd_common.auth import make_auth_dependencies
from herd_common.validation_errors import extends_body_limit
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.schemas.generate import ExtractedFile, GenerateResponse, GenerateWindow
from app.services import usage_repo
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AIClient,
    ai_is_configured,
    get_ai_client,
)
from app.services.availability_client import (
    AvailabilityUnavailableError,
    AvailabilityWindowRefusedError,
)
from app.services.booking_window import booking_window
from app.services.extractor import (
    LIMIT_REFUSAL_CHARGE_TOKENS,
    ExtractionBusy,
    ExtractionError,
    ExtractionUnavailable,
    LimitRefusal,
    extract_files,
)
from app.services.generator import (
    AVAILABILITY_UNAVAILABLE_DETAIL,
    AVAILABILITY_WINDOW_REFUSED_DETAIL,
    INVENTORY_UNAVAILABLE_DETAIL,
    GeneratorError,
    generate_topology,
)
from app.services.inventory_client import (
    InventorySummary,
    InventoryUnavailableError,
    fetch_inventory_summary,
    fetch_inventory_summary_for_window,
)
from app.services.llm_provider import Usage

logger = logging.getLogger(__name__)

get_current_user, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(prefix="/generate", tags=["generate"])


async def _bearer_token(authorization: str = Header(...)) -> str:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bearer token required")
    return authorization.split(" ", 1)[1]


InventoryLoader = Callable[[], Awaitable[InventorySummary]]


def _inventory_provider(
    token: str = Depends(_bearer_token),
) -> InventoryLoader:
    """Injectable factory: returns an awaitable the route invokes only AFTER
    its own gates (provider configured, quota, upload checks) pass, so a
    refused request makes no inventory call at all (issue #1035, the same
    ordering issue #709 gave the purpose routes). Tests override this
    dependency with a loader that returns a canned summary.

    An inventory failure answers 503 with a pinned detail, never the upstream
    error text, which names the internal inventory URL (issue #1036).
    """

    async def _load() -> InventorySummary:
        try:
            return await fetch_inventory_summary(token)
        except InventoryUnavailableError as e:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                INVENTORY_UNAVAILABLE_DETAIL,
            ) from e

    return _load


WindowInventoryLoader = Callable[[GenerateWindow], Awaitable[InventorySummary]]


def _window_inventory_provider(
    token: str = Depends(_bearer_token),
) -> WindowInventoryLoader:
    """The windowed summary's loader (issue #1948, AI-GEN-18): like
    `_inventory_provider`, invoked only after every gate passes. An inventory failure
    is the same pinned 503; a failed availability read is AI-GEN-19's pinned 503, and
    a window reservations refuses as a request is AI-GEN-19's pinned 422; each comes
    before any model call, with no upstream text.
    """

    async def _load(window: GenerateWindow) -> InventorySummary:
        try:
            return await fetch_inventory_summary_for_window(token, window)
        except InventoryUnavailableError as e:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                INVENTORY_UNAVAILABLE_DETAIL,
            ) from e
        except AvailabilityUnavailableError as e:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                AVAILABILITY_UNAVAILABLE_DETAIL,
            ) from e
        except AvailabilityWindowRefusedError as e:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                AVAILABILITY_WINDOW_REFUSED_DETAIL,
            ) from e

    return _load


WINDOW_HALF_GIVEN_DETAIL = "start_time and end_time must be given together"


def _request_window(
    start_time: datetime | None, end_time: datetime | None, now: datetime
) -> GenerateWindow | None:
    """The request's window as UTC instants, None without one, or a 422 (AI-GEN-1).

    Both times or neither; then what a reservation create refuses for the window, judged
    against `now` by `booking_window`, the check `POST /commit` makes too. Reads nothing,
    so a refused window makes no inventory or availability call.
    """
    if start_time is None and end_time is None:
        return None
    if start_time is None or end_time is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, WINDOW_HALF_GIVEN_DETAIL)
    try:
        start, end = booking_window(start_time, end_time, now)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    return GenerateWindow(start_time=start, end_time=end)


_UPLOAD_READ_CHUNK_BYTES = 64 * 1024


async def _read_uploads(
    files: list[UploadFile] | None, owner: uuid.UUID | None = None
) -> list[ExtractedFile]:
    """Read the uploaded parts, enforcing the count and size caps before
    anything is fully buffered (issue #705).

    The count cap is checked before any part is read at all. Each part is
    then read in 64 KiB chunks with a running per-file total (against
    `upload_max_file_bytes`) and a running aggregate total across every part
    read so far in this request (against `upload_max_files *
    upload_max_file_bytes`); the read loop aborts the instant either is
    exceeded, so a malicious part is never read past the chunk that first
    crosses its cap. `UploadFile.size` (a client-reported Content-Length on
    the part, when present) is not trusted for enforcement: it is only ever a
    hint, since a caller controls it independently of the bytes actually
    sent. `extract_files` still re-checks the same caps on the fully read
    data as defense in depth; this function's job is only to stop an
    oversized or excessive upload from being buffered in memory in the first
    place.

    The extraction never runs on the event loop: a PDF or a tgz is read in a capped
    child process and every other type in a worker thread (issues #1195, #1202, and
    #1409). A refusal is the 400 with its fixed detail; no free reader slot within the
    wait is a 503, and a failure of the reader itself is a 500, each with a fixed
    detail.
    """
    if not files:
        return []
    if len(files) > settings.upload_max_files:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Too many files: limit is {settings.upload_max_files}, got {len(files)}",
        )

    max_file_bytes = settings.upload_max_file_bytes
    max_aggregate_bytes = settings.upload_max_files * max_file_bytes
    aggregate_total = 0
    uploads: list[tuple[str, bytes]] = []

    for f in files:
        if not f.filename:
            continue
        chunks: list[bytes] = []
        file_total = 0
        while True:
            chunk = await f.read(_UPLOAD_READ_CHUNK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
            file_total += len(chunk)
            aggregate_total += len(chunk)
            if file_total > max_file_bytes:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"File '{f.filename}' exceeds limit of {max_file_bytes} bytes",
                )
            if aggregate_total > max_aggregate_bytes:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Upload total exceeds limit of {max_aggregate_bytes} bytes",
                )
        if not chunks:
            continue
        uploads.append((f.filename, b"".join(chunks)))
    if not uploads:
        return []
    try:
        return await extract_files(uploads, owner=owner)
    except ExtractionError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    except ExtractionBusy as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
    except ExtractionUnavailable as e:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(e)) from e


@router.post("", response_model=GenerateResponse)
# The body may hold every file `_read_uploads` accepts (issue #1466).
@extends_body_limit(lambda: settings.upload_max_files * settings.upload_max_file_bytes)
async def generate(
    prompt: str = Form(..., min_length=1, max_length=20000),
    files: list[UploadFile] | None = File(None),
    start_time: datetime | None = Form(None),
    end_time: datetime | None = Form(None),
    user=Depends(get_current_user),
    token: str = Depends(_bearer_token),
    load_inventory: InventoryLoader = Depends(_inventory_provider),
    load_window_inventory: WindowInventoryLoader = Depends(_window_inventory_provider),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> GenerateResponse:
    # The window is checked first, with the form's own checks: a 422 here reads
    # nothing (issue #1948).
    window = _request_window(start_time, end_time, datetime.now(timezone.utc))

    if not ai_is_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
        )

    user_id = uuid.UUID(user["sub"])
    await usage_repo.enforce_quota(db, user_id)

    try:
        extracted = await _read_uploads(files, owner=user_id)
    except HTTPException as e:
        # Issues #1202 and #1409: a PDF or tgz read that ended at a resource limit is
        # charged a fixed amount against the caller's quota (when one is set), so
        # hostile files that hold the readers are not free. The 400 is unchanged.
        if isinstance(e.__cause__, LimitRefusal):
            await usage_repo.record_failed_usage(
                db, user_id, Usage(input_tokens=LIMIT_REFUSAL_CHARGE_TOKENS, output_tokens=0)
            )
        raise

    # Only now, with every local gate passed, is inventory read (issue #1035). Without
    # a window this is exactly the summary of AI-GEN-3, by decision (issue #1948).
    if window is None:
        inventory = await load_inventory()
    else:
        inventory = await load_window_inventory(window)

    try:
        response, usage = await generate_topology(
            prompt=prompt,
            inventory=inventory,
            ai=ai,
            user_bearer_token=token,
            extracted_files=extracted,
            window=window,
        )
    except GeneratorError as e:
        # Issue #1034: meter what the failed request's provider calls spent
        # before answering the error, so a failing request is not free.
        await usage_repo.record_failed_usage(db, user_id, e.usage)
        # A GeneratorError carries a structured `detail` only when the failure
        # has machine-readable data the frontend renders (the unconnectable
        # 422's role/template pairs). Every other failure keeps its plain
        # string, so this stays a superset of the previous behavior.
        raise HTTPException(e.status_code, e.detail if e.detail is not None else e.message) from e

    await usage_repo.record_usage(
        db,
        user_id,
        usage,
        fallback_text=prompt + response.model_dump_json(),
    )

    logger.info(
        "ai_proposal_generated",
        extra={
            "device_count": len(response.devices),
            "edge_count": len(response.edges),
            "file_count": len(extracted),
        },
    )
    return response
