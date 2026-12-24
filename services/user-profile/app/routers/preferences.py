import logging
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.auth import caller_id as _caller_id
from herd_common.auth import make_auth_dependencies
from herd_common.internal_auth import internal_token_matches
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, answerable_object
from herd_common.validation_errors import FORWARD_ENVELOPE_BYTES, extends_body_limit
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.preferences import UserPreferences
from app.schemas.preferences import (
    PreferencesPatchRequest,
    PreferencesReplaceRequest,
    PreferencesResponse,
)
from app.services.preferences_service import get_or_create, patch, replace, reset

logger = logging.getLogger(__name__)

get_current_user_payload, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(tags=["preferences"])

# The three objects a preferences row stores and every route answers.
_STORED_OBJECTS = ("saved_filters", "page_sizes", "extras")


def _answer(prefs: UserPreferences) -> PreferencesResponse:
    """The answer for a preferences row: each stored object as it is, or, for one
    nested deeper than JSON_OBJECT_MAX_DEPTH levels, the object without the top-level
    keys that nest past it (OPS-PREF-10, issue #1842).

    Every write bounds the objects at that depth (OPS-PREF-9), so only a row stored
    before the bound can be deeper, and past 255 levels no response could serialize
    it: every read of the row would be a 500. Every other key is answered, so a
    notifications opt-out stored in `extras` beside a deep key is still read by the
    internal route. Each object that leaves keys out logs one warning naming the user
    and the object, never a key or the content. The stored row is not changed; a `PUT`
    or a `DELETE` replaces the stored object, and a `PATCH` merges into it and keeps
    the deep keys."""
    values = {}
    for name in _STORED_OBJECTS:
        value, withheld = answerable_object(getattr(prefs, name))
        if withheld:
            logger.warning(
                "Preferences of user %s hold a stored %s nested deeper than %d levels; "
                "answered without the keys that nest past it",
                prefs.user_id,
                name,
                JSON_OBJECT_MAX_DEPTH,
                extra={
                    "action": "preferences_object_withheld",
                    "user_id": str(prefs.user_id),
                    "preference": name,
                },
            )
        values[name] = value
    return PreferencesResponse(user_id=prefs.user_id, updated_at=prefs.updated_at, **values)


@router.get("/preferences", response_model=PreferencesResponse)
async def get_preferences_endpoint(
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    return _answer(await get_or_create(db, _caller_id(payload)))


@router.put("/preferences", response_model=PreferencesResponse)
async def put_preferences_endpoint(
    body: PreferencesReplaceRequest,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = _caller_id(payload)
    prefs = await replace(db, user_id, body.saved_filters, body.page_sizes, body.extras)
    logger.info(
        "Preferences replaced for user %s",
        user_id,
        extra={"action": "preferences_replace", "user_id": str(user_id)},
    )
    return _answer(prefs)


@router.patch("/preferences", response_model=PreferencesResponse)
# Notifications forwards here a preference update it admitted, with the default of
# every switch beside it (issues #1466 and #2385).
@extends_body_limit(lambda: FORWARD_ENVELOPE_BYTES)
async def patch_preferences_endpoint(
    body: PreferencesPatchRequest,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = _caller_id(payload)
    return _answer(
        await patch(
            db,
            user_id,
            body.saved_filters,
            body.page_sizes,
            body.extras,
            body.saved_filter_fields,
            body.notification_switches,
        )
    )


@router.delete("/preferences", response_model=PreferencesResponse)
async def delete_preferences_endpoint(
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = _caller_id(payload)
    prefs = await reset(db, user_id)
    logger.info(
        "Preferences reset for user %s",
        user_id,
        extra={"action": "preferences_reset", "user_id": str(user_id)},
    )
    return _answer(prefs)


def _require_internal_token(x_internal_token: str | None) -> None:
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal token",
        )


@router.get("/preferences/internal", response_model=PreferencesResponse)
async def get_preferences_internal(
    user_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
):
    """Service-to-service read of a user's preferences, guarded by INTERNAL_API_TOKEN.

    Auto-creates the row if missing so callers can rely on a stable shape.
    """
    _require_internal_token(x_internal_token)
    return _answer(await get_or_create(db, user_id))
