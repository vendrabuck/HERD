"""POST /api/ai/templates/suggest-identity: admin-only hardware identity suggest.

Single forced tool_use call to the AI model; returns vendor, model,
optional part_number, confidence, and reasoning. Feature-gated by
ai_is_configured(): 503 when the provider is unconfigured. Used by the
template editor's "Suggest with AI" button.
"""

import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from herd_common.auth import make_auth_dependencies
from herd_common.read_transaction import end_read_transaction
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.services import usage_repo
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_PROVIDER_UNREACHABLE_DETAIL,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AIReplyCutError,
    ai_is_configured,
    get_ai_client,
)

logger = logging.getLogger(__name__)

AI_SUGGESTION_FAILED_DETAIL = "AI suggestion failed"
AI_SUGGESTION_CUT_DETAIL = (
    "The AI's answer was too long and was cut off, so nothing was suggested. Enter the vendor "
    "and model yourself, or ask an administrator to raise the limit (AI_MAX_TOKENS, or the model's "
    "context window)."
)

# Pinned 502 detail for a suggestion that does not fit the response schema
# (issue #1036). The pydantic error text embeds the model's invalid values, so
# it never reaches the client.
AI_SUGGESTION_MALFORMED_DETAIL = "AI returned a malformed suggestion"

_get_current_user, require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(prefix="/templates", tags=["templates"])


class SuggestIdentityRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4000)
    sections: list[dict[str, Any]] | None = None


class SuggestIdentityResponse(BaseModel):
    vendor: str
    model: str
    part_number: str | None = None
    confidence: Literal["low", "medium", "high"]
    reasoning: str


@router.post("/suggest-identity", response_model=SuggestIdentityResponse)
async def suggest_identity(
    body: SuggestIdentityRequest,
    admin=Depends(require_admin),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> SuggestIdentityResponse:
    if not ai_is_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
        )

    user_id = uuid.UUID(admin["sub"])
    await usage_repo.enforce_quota(db, user_id)
    await end_read_transaction(db)

    try:
        result, usage = await ai.suggest_template_identity(
            name=body.name,
            description=body.description,
            sections=body.sections,
        )
    except AIProviderUnavailableError as e:
        # Configured but unreachable endpoint: a 503, matching the issue #131
        # standardization. Caught before AIError (its subclass).
        logger.warning("ai_template_identity_provider_unreachable: %s", e)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_PROVIDER_UNREACHABLE_DETAIL,
        ) from e
    except AIError as e:
        # Fixed detail (issue #713): provider text stays in the server log.
        logger.exception("ai_template_identity_suggestion_failed")
        # Issue #1034: a provider that answered without the expected tool
        # call still spent tokens; meter what it reported.
        await usage_repo.record_failed_usage(db, user_id, usage_repo.usage_of(e))
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            AI_SUGGESTION_CUT_DETAIL
            if isinstance(e, AIReplyCutError)
            else AI_SUGGESTION_FAILED_DETAIL,
        ) from e

    await usage_repo.record_usage(
        db,
        user_id,
        usage,
        fallback_text=body.name + str(result),
    )

    try:
        return SuggestIdentityResponse.model_validate(result)
    except ValidationError as e:
        # Issue #1036 (the #887 rule): model output never enters a log. Log
        # only the shape of the failure, the field locations and error types
        # with the input values dropped; the detail is fixed text.
        logger.warning(
            "ai_template_identity_suggestion_malformed",
            extra={"errors": e.errors(include_input=False, include_url=False)},
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, AI_SUGGESTION_MALFORMED_DETAIL) from e
