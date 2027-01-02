"""POST /classify-purpose/preview and POST /internal/classify-purpose:
lab purpose classification (issue #646 phase 2, ADR 0013 points 8-11).

Both routes are gated by `ai_purpose_classification_enabled` at the route
boundary exactly like `ai_recipe_authoring_enabled` (see
app/routes/recipes.py's `require_recipe_authoring`): the flag dependency is
declared first, so a disabled feature refuses with the pinned 403 detail
before auth or provider configuration are even evaluated. `ai_is_configured()`
then gates with the shared 503, matching every other AI route, and the
daily quota gates with 429. Both run BEFORE the signal gather (issue #709):
the gather fans out to inventory and cabling, so an unconfigured provider
or an over-quota caller must not be able to drive that fan-out.

Issue #706: the flag-off 403 carries a structured detail,
`{"error": "purpose_classification_disabled", "message": <the readable
string below>}`, the same `{"error": ...}` shape other closed-by-default
cross-service guards in this codebase already use (see CLAUDE.md's
device_in_use/secret_in_use guards). `/internal/classify-purpose` can also
403 on an internal-token mismatch (`_check_internal_token` below), a
different problem with the same status code; the reservations-service
caller distinguishes the two by this marker rather than by status code
alone, so a bad token is never misread as the feature being off.

Issue #2648: every 429, 502, and 503 of the internal route carries `reason`, a
word of `herd_common.purpose_refusal.PurposeRefusal`, beside its `detail`: the
status alone cannot say whether the answer for this reservation was unusable or
nothing could be asked. Issue #2662: an error of this service itself has such an
answer too while no model was asked; once one was, it stays a 500.

One forced classify_purpose tool call per request, through the LLMProvider
abstraction (app/services/purpose_classifier.py). A signal-fetch failure
(inventory, cabling, or the transcript read) never fails the request: see
app/services/purpose_signals.py, which logs a warning and simply omits that
signal from the response's signals_used list.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from herd_common.auth import make_auth_dependencies
from herd_common.internal_auth import internal_token_matches
from herd_common.purpose_refusal import PurposeRefusal
from herd_common.read_transaction import end_read_transaction
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.routes.bearer import bearer_token
from app.schemas.purpose import (
    InternalClassifyRequest,
    PreviewClassifyRequest,
    PurposeClassification,
)
from app.services import purpose_signals, usage_repo
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_PROVIDER_UNREACHABLE_DETAIL,
    AICallTimeoutError,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AIReplyCutError,
    ai_is_configured,
    get_ai_client,
)
from app.services.purpose_classifier import PurposeClassifierError, classify_purpose

logger = logging.getLogger(__name__)

# Structured marker (issue #706): the reservations-service caller checks
# `detail["error"]` for this exact value to distinguish "the feature is off"
# from any other 403 this route can answer (an internal-token mismatch, most
# likely). `message` keeps the original human-readable string available
# under a stable key, since a plain string body is what a pre-#706 caller
# (or a human hitting this route directly) still expects to read.
PURPOSE_CLASSIFICATION_DISABLED_MARKER = "purpose_classification_disabled"
PURPOSE_CLASSIFICATION_DISABLED_MESSAGE = "Purpose classification is disabled"
PURPOSE_CLASSIFICATION_DISABLED_DETAIL = {
    "error": PURPOSE_CLASSIFICATION_DISABLED_MARKER,
    "message": PURPOSE_CLASSIFICATION_DISABLED_MESSAGE,
}
AI_CLASSIFICATION_FAILED_DETAIL = "AI classification failed"
AI_CLASSIFICATION_CUT_DETAIL = (
    "The AI's answer was too long and was cut off, so the purpose was not classified. Ask an "
    "administrator to raise the limit (AI_MAX_TOKENS, or the model's context window)."
)

NOT_STARTED_DETAIL = "Purpose classification could not be started"

# The most seconds the internal route waits for its own database before it asks. SQLAlchemy
# waits 30 for a pooled connection, as long as reservations waits for the whole answer
# (PURPOSE_CLASSIFY_TIMEOUT_SECONDS), which would then count an attempt for a full pool.
GATE_TIMEOUT_S = 5.0

_get_current_user, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(tags=["purpose-classification"])


def require_purpose_classification() -> None:
    """Boundary enforcement of the default-off flag (the issue #113
    discipline): the routes are refused, not merely undocumented, when the
    flag is off. Mirrors app/routes/recipes.py's require_recipe_authoring.

    The detail is the structured PURPOSE_CLASSIFICATION_DISABLED_DETAIL
    (issue #706), not a plain string, so the reservations-service reconciler
    can tell this 403 apart from an internal-token mismatch on
    /internal/classify-purpose (see _check_internal_token below), which
    answers the same status code for an unrelated reason.
    """
    if not settings.ai_purpose_classification_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, PURPOSE_CLASSIFICATION_DISABLED_DETAIL)


def _check_internal_token(x_internal_token: str) -> None:
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid internal token")


class PurposeRefused(HTTPException):
    """No classification, and the fixed word that says why. Every refusal of the gate and of
    the classification itself is one, so none can go out without its word. Raised out of a
    route it answers as any HTTPException does; the internal route adds the word."""

    def __init__(self, status_code: int, detail: object, reason: PurposeRefusal) -> None:
        super().__init__(status_code, detail)
        self.reason = reason


# The statuses with which a provider refuses a request for what is in it: malformed or too long
# for the model (400, 422), too large (413). No other status is about the request: a wrong key
# is 401 or 403, an unknown model 404, the rate limit 429, and an outage 5xx.
_REQUEST_REFUSED_STATUSES = frozenset({400, 413, 422})


def _reason_of_failure(error: AIError) -> PurposeRefusal:
    """Whose failure this is. An error that carries a `usage` had a request answered, in this
    attempt or the one before, so the tokens are spent and the failure is the ask's own, even
    when what ended it was the provider; one without is the provider's, and of those the
    refusal of the request itself has its own word, since it can be the reservation's."""
    if isinstance(error, AIReplyCutError):
        return PurposeRefusal.ANSWER_CUT
    if error.usage is not None:
        return PurposeRefusal.ANSWER_UNUSABLE
    if isinstance(error, AICallTimeoutError):
        return PurposeRefusal.MODEL_TIMEOUT
    if isinstance(error, AIProviderUnavailableError):
        return PurposeRefusal.PROVIDER_UNREACHABLE
    # The provider's own error, which the AIClient chains (the SDKs' have a `status_code`).
    if getattr(error.__cause__, "status_code", None) in _REQUEST_REFUSED_STATUSES:
        return PurposeRefusal.REQUEST_REFUSED
    return PurposeRefusal.PROVIDER_ERROR


async def _gate_before_gather(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Provider-configured (503) then quota (429), evaluated before any
    signal fetch is issued (issue #709). Every sibling AI route gates in this
    order before doing work; the gather is this route's work."""
    if not ai_is_configured():
        raise PurposeRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
            PurposeRefusal.NOT_CONFIGURED,
        )
    try:
        await usage_repo.enforce_quota(db, user_id)
    except HTTPException as over:
        raise PurposeRefused(over.status_code, over.detail, PurposeRefusal.OWNER_QUOTA) from None


async def _run_classification(
    ai: AIClient,
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    categories: list[str],
    signals_block: str,
    signals_used: list[str],
    classification_pass: str,
) -> PurposeClassification:
    await end_read_transaction(db)
    try:
        result, usage = await classify_purpose(
            ai, categories=categories, signals_block=signals_block
        )
    except PurposeClassifierError as e:
        # Issue #1034 on every failure branch: meter what the attempts spent.
        await usage_repo.record_failed_usage(db, user_id, usage_repo.usage_of(e))
        raise PurposeRefused(
            status.HTTP_502_BAD_GATEWAY, str(e), PurposeRefusal.ANSWER_UNUSABLE
        ) from e
    except AIProviderUnavailableError as e:
        await usage_repo.record_failed_usage(db, user_id, usage_repo.usage_of(e))
        logger.warning("ai_purpose_classification_provider_unreachable: %s", e)
        raise PurposeRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_PROVIDER_UNREACHABLE_DETAIL,
            _reason_of_failure(e),
        ) from e
    except AIError as e:
        # Fixed detail (issue #713): the provider's status/body text is logged
        # server-side with the traceback and never reaches the client.
        logger.exception("ai_purpose_classification_failed")
        await usage_repo.record_failed_usage(db, user_id, usage_repo.usage_of(e))
        cut = isinstance(e, AIReplyCutError)
        raise PurposeRefused(
            status.HTTP_502_BAD_GATEWAY,
            AI_CLASSIFICATION_CUT_DETAIL if cut else AI_CLASSIFICATION_FAILED_DETAIL,
            _reason_of_failure(e),
        ) from e

    await usage_repo.record_usage(db, user_id, usage, fallback_text=signals_block)

    return PurposeClassification(
        distribution=result["distribution"],
        top_category=result["distribution"][0]["category"],
        pass_=classification_pass,
        model=settings.ai_model,
        rationale=result["rationale"],
        generated_at=datetime.now(UTC),
        signals_used=signals_used,
    )


@router.post("/classify-purpose/preview", response_model=PurposeClassification)
async def classify_purpose_preview(
    body: PreviewClassifyRequest,
    _flag: None = Depends(require_purpose_classification),
    user=Depends(_get_current_user),
    token: str = Depends(bearer_token),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> PurposeClassification:
    user_id = uuid.UUID(user["sub"])
    await _gate_before_gather(db, user_id)
    await end_read_transaction(db)

    signals_block, signals_used = await purpose_signals.gather_preview_signals(
        token=token,
        purpose=body.purpose,
        topology_id=body.topology_id,
        device_ids=body.device_ids,
        dynamic_requests=body.dynamic_requests,
    )
    return await _run_classification(
        ai,
        db,
        user_id=user_id,
        categories=body.categories,
        signals_block=signals_block,
        signals_used=signals_used,
        classification_pass="creation",
    )


@router.post("/internal/classify-purpose", response_model=PurposeClassification)
async def classify_purpose_internal(
    body: InternalClassifyRequest,
    _flag: None = Depends(require_purpose_classification),
    x_internal_token: str = Header(...),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> PurposeClassification | JSONResponse:
    _check_internal_token(x_internal_token)
    try:
        return await _classify_ended_reservation(body, ai, db)
    except PurposeRefused as refused:
        answer = refused
    except Exception:
        # A 500 counts an attempt of the reservation (RES-PURPOSE-7), which bounds what one
        # can spend. Before the first model request there is nothing to bound.
        if ai.asked_for_a_call:
            raise
        logger.exception("ai_purpose_classification_failed_before_asking")
        answer = PurposeRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            NOT_STARTED_DETAIL,
            PurposeRefusal.FAILED_BEFORE_ASKING,
        )
    return JSONResponse(
        status_code=answer.status_code,
        content={"detail": answer.detail, "reason": answer.reason},
    )


async def _classify_ended_reservation(
    body: InternalClassifyRequest, ai: AIClient, db: AsyncSession
) -> PurposeClassification:
    async with asyncio.timeout(GATE_TIMEOUT_S):
        await _gate_before_gather(db, body.user_id)
        await end_read_transaction(db)

    signals_block, signals_used = await purpose_signals.gather_internal_signals(
        db,
        reservation_id=body.reservation_id,
        purpose=body.purpose,
        device_ids=body.device_ids,
        dynamic_requests=body.dynamic_requests,
        start_time=body.start_time,
        end_time=body.end_time,
        status=body.status,
    )
    return await _run_classification(
        ai,
        db,
        user_id=body.user_id,
        categories=body.categories,
        signals_block=signals_block,
        signals_used=signals_used,
        classification_pass="end",
    )
