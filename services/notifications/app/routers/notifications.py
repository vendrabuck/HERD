import logging
import uuid

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from herd_common.auth import caller_id as _caller_id
from herd_common.auth import log_unusable_key, make_auth_dependencies
from herd_common.internal_client import ForwardedAuth, call_service
from herd_common.jwt_codec import decode_access_token
from herd_common.upstream_body import UpstreamBodyUnusable
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.schemas.notification import (
    MarkAllReadResponse,
    NotificationList,
    NotificationResponse,
    UnreadCount,
)
from app.schemas.preferences import NotificationPreferences, NotificationPreferencesUpdate
from app.services import notification_service
from app.services.preferences_client import get_preferences_client, read_stored_preferences

logger = logging.getLogger(__name__)

get_current_user_payload, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

_bearer = HTTPBearer()


def get_bearer_credentials(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
) -> HTTPAuthorizationCredentials:
    """Return the raw bearer credentials after validating the JWT.

    Used by the preferences proxy endpoints to forward the caller's JWT to the
    user-profile service. `get_current_user_payload` discards the raw token
    after verification, so we re-verify here with the raw string on hand.
    """
    try:
        payload = decode_access_token(
            credentials.credentials, settings.secret_key, settings.algorithm
        )
        if payload.get("sub") is None:
            raise jwt.InvalidTokenError("missing sub")
    except jwt.PyJWTError as exc:
        # PyJWTError covers InvalidTokenError and InvalidKeyError, which PyJWT
        # raises while preparing the verification key, so both answer 401; a key
        # error is also logged.
        log_unusable_key(logger, exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    return credentials


router = APIRouter(tags=["notifications"])

PREFERENCES_TOO_LARGE_DETAIL = "The merged notification preferences are too large to store"
# A 200 from user-profile whose body cannot be used (INTEG-PREFS-3, issue #2256).
PREFERENCES_UNREADABLE_DETAIL = "user-profile answer could not be read"


def _forwarded_auth(credentials: HTTPAuthorizationCredentials) -> ForwardedAuth:
    return ForwardedAuth(authorization=f"Bearer {credentials.credentials}")


@router.get("/notifications", response_model=NotificationList)
async def list_notifications(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    unread_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = _caller_id(payload)
    items, total, unread = await notification_service.list_for_user(
        db, user_id, limit=limit, offset=offset, unread_only=unread_only
    )
    return NotificationList(
        items=[NotificationResponse.model_validate(i) for i in items],
        total=total,
        unread=unread,
    )


@router.get("/notifications/unread-count", response_model=UnreadCount)
async def get_unread_count(
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    return UnreadCount(count=await notification_service.unread_count(db, _caller_id(payload)))


@router.patch("/notifications/{notification_id}/read", response_model=NotificationResponse)
async def mark_read(
    notification_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    notification = await notification_service.mark_read(db, _caller_id(payload), notification_id)
    if notification is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return notification


@router.post("/notifications/read-all", response_model=MarkAllReadResponse)
async def mark_all_read(
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    updated = await notification_service.mark_all_read(db, _caller_id(payload))
    return MarkAllReadResponse(updated=updated)


@router.delete("/notifications/{notification_id}", status_code=204)
async def delete_notification(
    notification_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    ok = await notification_service.delete_one(db, _caller_id(payload), notification_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Notification not found")


@router.get("/notifications/preferences", response_model=NotificationPreferences)
async def get_preferences(
    credentials: HTTPAuthorizationCredentials = Depends(get_bearer_credentials),
):
    return await _fetch_prefs_via_jwt(credentials)


@router.put("/notifications/preferences", response_model=NotificationPreferences)
async def put_preferences(
    body: NotificationPreferencesUpdate,
    credentials: HTTPAuthorizationCredentials = Depends(get_bearer_credentials),
    payload: dict = Depends(get_current_user_payload),
):
    """Store the switches the body names and answer all of them as stored.

    user-profile merges them under its row lock (INTEG-PREFS-4), so nothing is read
    first: a copy read here could be older than what another save stored.
    """
    changed = {
        "channels": body.channels.model_dump(exclude_unset=True) if body.channels else {},
        "events": body.events or {},
    }
    defaults = NotificationPreferences.with_defaults(None).model_dump()
    try:
        resp = await call_service(
            settings.user_profile_service_url.rstrip("/"),
            "PATCH",
            "/preferences",
            json_body={"notification_switches": {"changed": changed, "defaults": defaults}},
            timeout=settings.user_profile_timeout_seconds,
            auth=_forwarded_auth(credentials),
        )
    except httpx.HTTPError as exc:
        logger.warning("Failed to write preferences", exc_info=True)
        raise HTTPException(status_code=503, detail="user-profile unreachable") from exc
    finally:
        # Whatever the answer: one that did not arrive may follow a save that did.
        get_preferences_client().invalidate(_caller_id(payload))

    if resp.status_code == 413:
        # The update was over user-profile's request body limit (issue #1466): a client
        # error, relayed as one, never as the service being down.
        raise HTTPException(status_code=413, detail=PREFERENCES_TOO_LARGE_DETAIL)
    return _preferences_in(resp)


async def _fetch_prefs_via_jwt(
    credentials: HTTPAuthorizationCredentials,
) -> NotificationPreferences:
    try:
        resp = await call_service(
            settings.user_profile_service_url.rstrip("/"),
            "GET",
            "/preferences",
            timeout=settings.user_profile_timeout_seconds,
            auth=_forwarded_auth(credentials),
        )
    except httpx.HTTPError as exc:
        logger.warning("Failed to read preferences", exc_info=True)
        raise HTTPException(status_code=503, detail="user-profile unreachable") from exc
    return _preferences_in(resp)


def _preferences_in(resp: httpx.Response) -> NotificationPreferences:
    """The preferences in user-profile's answer to a read or a save, or the 503 for an
    answer that holds none (INTEG-PREFS-3)."""
    if resp.status_code >= 400:
        raise HTTPException(status_code=503, detail=f"user-profile error: {resp.status_code}")
    try:
        return read_stored_preferences(resp)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "user-profile answered a preferences request with an unusable body (%s)",
            exc.reason,
            extra={"action": "prefs_read_malformed", "reason": exc.reason},
        )
        raise HTTPException(status_code=503, detail=PREFERENCES_UNREADABLE_DETAIL) from None
