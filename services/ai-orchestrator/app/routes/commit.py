import logging

from fastapi import APIRouter, Depends, HTTPException
from herd_common.auth import make_auth_dependencies
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES, extends_body_limit

from app.config import settings
from app.routes.bearer import bearer_token
from app.schemas.generate import CommitRequest, CommitResponse
from app.services.committer import CommitError, commit_proposal

logger = logging.getLogger(__name__)

get_current_user, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(prefix="/commit", tags=["commit"])


@router.post("", response_model=CommitResponse)
# A commit describes a whole topology (its devices with their configurations, its
# links and elements) and builds a canvas from it: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def commit(
    req: CommitRequest,
    user=Depends(get_current_user),
    token: str = Depends(bearer_token),
) -> CommitResponse:
    user_id = str(user.get("sub") or user.get("id") or "")
    try:
        return await commit_proposal(req, token, user_id)
    except CommitError as e:
        raise HTTPException(e.status_code, e.message) from e
