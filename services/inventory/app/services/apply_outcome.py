"""One judgement of an execution answer to a config apply, for both apply paths.

Issue #1094. The immediate apply (`device_configs.apply_config_version`) and the
scheduled apply (`apply_scheduler.fire_job`) push the same thing to the same
execution endpoint family, so they must agree on two questions:

1. Did the apply succeed? Only a 2xx answer whose JSON body is an object carrying a
   run `status` of `SUCCESS` (any case) is a success. A status that is missing or
   not a string, or a body `read_json_body` refuses (not JSON, nested past the
   decoder's limit, text no response can render again, not an object), is a failure,
   never a success by default (the scheduler's issue #720 rule, now the only rule).
2. Which version does the device have applied? `devices.current_config_version_id`
   moves to the version on every successful apply that pushed for real, whichever
   path pushed it; a dry run pushes nothing and leaves the pointer alone
   (`move_current_config_pointer`).

Both paths also refuse, before any call to execution, a version whose stored config
nests deeper than the request bound (`stored_config_too_deep`, CFG-VER-3, issue
#1842), with the fixed text `STORED_CONFIG_TOO_DEEP_DETAIL` the config-version routes
answer it with too.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from herd_common.configure_runs import CONFIGURE_NOT_STARTED_ERRORS
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than
from herd_common.upstream_body import UpstreamBodyUnusable, is_uuid_text, read_json_body
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion

logger = logging.getLogger(__name__)

# Pinned (issues #720, #1094): tests match on these exact strings.
MALFORMED_ANSWER_ERROR = "execution returned malformed JSON"
NON_SUCCESS_ERROR = "execution returned non-success status"

# The `error` of an apply whose outcome HERD does not know (issue #2296, CFG-APPLY-7): the
# request may have reached execution, and nothing said how the run ended.
OUTCOME_NOT_KNOWN_ERROR = (
    "it is not known whether the configuration was applied ({why}); check the device before "
    "applying again"
)

# The httpx errors raised before the request can have reached execution, so nothing was
# applied. After any other one a run may have started.
NOT_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
)

# Execution answers when the run has ended. Beside the driver call it reads the caller's
# grant (5 seconds), the device, and the template (10 each) and may install the driver's
# dependencies (60). A download of the package can outlast this; the outcome is then not
# known yet, never a failure.
EXECUTE_ANSWER_MARGIN_SECONDS = 90

# Allowed between the clocks of inventory and execution.
CLOCK_ALLOWANCE_SECONDS = 30


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def execute_timeout() -> httpx.Timeout:
    """How long both apply paths wait for execution (issue #2296)."""
    return httpx.Timeout(
        15.0, read=settings.execution_timeout_seconds + EXECUTE_ANSWER_MARGIN_SECONDS
    )


# A stored config nested deeper than the request bound (INV-COL-7) is refused by every
# route that answers, compares, copies, or applies the config body, and by the
# scheduled apply (CFG-VER-3, issues #1842 and #1857). A config is one object a driver
# is given whole, so an answer or an apply leaving keys out would be a misread; past
# 255 levels no answer could serialize it at all.
STORED_CONFIG_TOO_DEEP_DETAIL = (
    f"Stored configuration is nested deeper than {JSON_OBJECT_MAX_DEPTH} levels and "
    "cannot be read or restored; create a new version to replace it"
)


def stored_config_too_deep(version: DeviceConfigVersion) -> bool:
    """Whether `version`'s stored config nests deeper than JSON_OBJECT_MAX_DEPTH
    levels, logging one warning naming the version and the device by id, never the
    content, when it does. Only a version stored before the bound can be one."""
    if not nested_deeper_than(version.config, JSON_OBJECT_MAX_DEPTH):
        return False
    logger.warning(
        "Config version %s of device %s stores a config nested deeper than %d levels; refused",
        version.id,
        version.device_id,
        JSON_OBJECT_MAX_DEPTH,
        extra={
            "action": "config_version_too_deep",
            "version_id": str(version.id),
            "device_id": str(version.device_id),
        },
    )
    return True


# Logged upstream text is capped so a large error page cannot flood the log.
_LOGGED_BODY_LIMIT = 2000


@dataclass(frozen=True)
class ApplyOutcome:
    """What one execution answer means for an apply.

    `succeeded` is the one success rule. `run_status` is the run's own status in
    lower case when execution named one (`success`, `failed`, `timeout`), else
    `failed`. `run_id` is null when the answer named none or named a non-UUID.
    `error` is null on success. `started_at` is the run's, null when not given.
    """

    succeeded: bool
    run_status: str
    run_id: uuid.UUID | None
    error: str | None
    started_at: datetime | None = None

    @property
    def job_status(self) -> str:
        """The apply job's terminal status: `success` or `failed`."""
        return "success" if self.succeeded else "failed"


def _parse_run_id(value: object) -> uuid.UUID | None:
    return uuid.UUID(value) if is_uuid_text(value) else None


def _parse_started_at(value: object) -> datetime | None:
    try:
        started = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started


def not_started(resp) -> bool:
    """Whether execution answered that it did not start this configure and that the same
    one may be sent again: the device is held by another one, or it came too late."""
    if resp.status_code != 409:
        return False
    try:
        detail = read_json_body(resp, expect=dict).get("detail")
    except UpstreamBodyUnusable:
        return False
    return isinstance(detail, dict) and detail.get("error") in CONFIGURE_NOT_STARTED_ERRORS


def judge_success_answer(resp) -> ApplyOutcome:
    """Judge a 2xx answer from execution `POST /execute` or `/execute/internal`."""
    try:
        data = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        logger.warning("config apply: execution answered an unusable body (%s)", exc.reason)
        return ApplyOutcome(False, "failed", None, MALFORMED_ANSWER_ERROR)
    run_id = _parse_run_id(data.get("id"))
    raw_status = data.get("status")
    if not isinstance(raw_status, str):
        return ApplyOutcome(False, "failed", run_id, NON_SUCCESS_ERROR)
    run_status = raw_status.lower()
    if run_status == "success":
        started_at = _parse_started_at(data.get("started_at"))
        return ApplyOutcome(True, "success", run_id, None, started_at)
    error = data.get("error")
    return ApplyOutcome(
        False, run_status, run_id, error if isinstance(error, str) and error else NON_SUCCESS_ERROR
    )


async def move_current_config_pointer(
    db: AsyncSession,
    device_id: uuid.UUID,
    version_id: uuid.UUID,
    applied_at: datetime | None = None,
) -> None:
    """Point the device at the version it now has applied. The caller commits.

    `applied_at` is when the run started (now when execution did not say). Real configures
    of a device never overlap (CFG-EXEC-22), so that order is the device's own, and an
    outcome recorded late leaves the pointer of a newer apply where it is (issue #2296).
    Two runs are compared by the one clock that wrote both times, execution's, so a time
    within the allowance is stored as it is: cut to inventory's clock, the newer of two
    could come before the older. A time further ahead is cut, since it would hold the
    pointer until then, against every apply that succeeds meanwhile.
    """
    now = _utc_now()
    latest = now + timedelta(seconds=CLOCK_ALLOWANCE_SECONDS)
    applied_at = min((applied_at or now).astimezone(timezone.utc), latest)
    await db.execute(
        update(Device)
        .where(
            Device.id == device_id,
            or_(
                Device.current_config_applied_at.is_(None),
                Device.current_config_applied_at <= applied_at,
            ),
        )
        .values(current_config_version_id=version_id, current_config_applied_at=applied_at)
        .execution_options(synchronize_session=False)
    )


async def record_run_on_version(
    db: AsyncSession, version_id: uuid.UUID, run_id: uuid.UUID | None
) -> None:
    """Name the last run on the version it applied. The caller commits.

    A version goes with its device, and the device may have been deleted while execution
    worked (issue #2629). The run is then recorded on nothing, which is no error: the
    caller still says how it ended.

    An apply that also moves the pointer does that first (`move_current_config_pointer`):
    a delete of the device locks the device before its versions, so an immediate apply that
    held the version while it waited for the device would deadlock with it. Both paths keep
    that order, or they would deadlock with each other.
    """
    written = await db.execute(
        update(DeviceConfigVersion)
        .where(DeviceConfigVersion.id == version_id)
        .values(last_apply_run_id=run_id)
        .execution_options(synchronize_session=False)
    )
    if not written.rowcount:
        logger.info(
            "config version %s was deleted while its apply ran; run %s is not recorded on it",
            version_id,
            run_id,
            extra={"action": "apply_run_not_recorded", "version_id": str(version_id)},
        )


def unreachable_error(exc: BaseException) -> str:
    """The stored and returned text for a transport error reaching execution.

    Issue #1093: an httpx exception's text carries the internal execution URL,
    so rows and answers get the class name only; the full text goes to the log
    message.
    """
    logger.warning("config apply: execution service unreachable: %r", exc)
    return f"execution service unreachable ({type(exc).__name__})"


def refusal_error(resp) -> str:
    """The stored and returned text for an execution answer of 400 or more.

    Issue #1093: never the upstream body. The text is the status, plus the
    `message` of a structured detail object (such as `driver_cannot_configure`
    or `device_has_no_driver`), which execution authors for the operator. A
    plain string detail, a validation list, or a body `read_json_body` cannot use
    (not JSON, too deep, or holding text no response can render again; issue #2033)
    adds nothing; the raw body goes to the log message.
    """
    text = f"execution answered HTTP {resp.status_code}"
    raw = getattr(resp, "text", "")
    logger.warning(
        "config apply: execution answered HTTP %s: %s",
        resp.status_code,
        str(raw)[:_LOGGED_BODY_LIMIT],
    )
    try:
        detail = read_json_body(resp, expect=dict).get("detail")
    except UpstreamBodyUnusable:
        return text
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message:
            return f"{text}: {message}"
    return text
