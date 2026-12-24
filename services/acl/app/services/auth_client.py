"""Acl's reads of a user's group ids from the auth service.

Each read has two outcomes. It returns the user's groups, an empty list when auth
answered that the user has none or that the account is refused; or it raises
`GroupsUnavailable` when auth did not answer that question (issue #2254), a 200 whose
body cannot be used included (issue #2256). A route turns the second into a 503
(`groups_unavailable`), never into "no grant", so a caller that can ask again
(inventory's apply scheduler) can tell the two apart. Every other caller in HERD reads
any status but 200 as "no grant".
"""

import logging
import uuid

import httpx
from fastapi import HTTPException
from herd_common.internal_client import ForwardedAuth, InternalTokenAuth, call_service
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings

logger = logging.getLogger(__name__)

# Pinned: tests match on this exact string.
GROUPS_UNAVAILABLE_DETAIL = (
    "Could not read the user's groups, so the permission was not checked. Retry the request."
)


class GroupsUnavailable(Exception):
    """Auth did not say which groups the user is in. `reason` is HERD's own text."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"user groups unavailable: {reason}")
        self.reason = reason


def groups_unavailable() -> HTTPException:
    """The 503 every permission route answers when the groups could not be read."""
    return HTTPException(status_code=503, detail=GROUPS_UNAVAILABLE_DETAIL)


async def _read_groups(
    auth_service_url: str,
    path: str,
    user_id: uuid.UUID,
    auth: ForwardedAuth | InternalTokenAuth,
    *,
    refused_status: int,
) -> list[uuid.UUID]:
    """The group ids auth answers at `path`, bounded by AUTH_TIMEOUT_SECONDS.

    `refused_status` is the one status by which that route says the account itself is
    refused: no groups. A transport error, any other status, and a 200 body that cannot
    be used raise `GroupsUnavailable`: one `read_json_body` refuses (not JSON, nested too
    deep, not a list), or a list with one entry that is not an object with a UUID `id` in
    the canonical spelling (`is_uuid_text`).
    """
    try:
        resp = await call_service(
            auth_service_url, "GET", path, timeout=settings.auth_timeout_seconds, auth=auth
        )
    except httpx.HTTPError as exc:
        reason = type(exc).__name__
    else:
        if resp.status_code == refused_status:
            return []
        if resp.status_code != 200:
            reason = f"status {resp.status_code}"
        else:
            try:
                rows = read_json_body(resp, expect=list)
                if not all(isinstance(row, dict) and is_uuid_text(row.get("id")) for row in rows):
                    raise UpstreamBodyUnusable(WRONG_FIELD)
                return [uuid.UUID(row["id"]) for row in rows]
            except UpstreamBodyUnusable as exc:
                reason = exc.reason
    logger.warning(
        "Could not read a user's groups from the auth service (%s): user_id=%s",
        reason,
        user_id,
        extra={"action": "user_groups_unavailable", "user_id": str(user_id)},
    )
    raise GroupsUnavailable(reason)


async def fetch_user_groups(
    auth_service_url: str, user_id: uuid.UUID, token: str
) -> list[uuid.UUID]:
    """Group ids of a user, asked with the caller's own JWT.

    Auth's `GET /groups/user/{user_id}` answers 401 when the caller's account is
    inactive or gone, or its token is refused: no groups.
    """
    return await _read_groups(
        auth_service_url,
        f"/groups/user/{user_id}",
        user_id,
        ForwardedAuth(authorization=f"Bearer {token}"),
        refused_status=401,
    )


async def fetch_user_groups_internal(
    auth_service_url: str, user_id: uuid.UUID, internal_token: str
) -> list[uuid.UUID]:
    """Group ids of a user, asked with the internal token.

    For a caller with no user JWT to forward: POST /internal/check (issue #704), where
    a background job's authority is checked with only its creator's user_id. Auth's
    `GET /internal/users/{user_id}/groups` answers 404 for an unknown or inactive
    account: no groups. Without a token nothing is asked, so the groups are unavailable.
    """
    if not internal_token:
        raise GroupsUnavailable("no internal token configured")
    return await _read_groups(
        auth_service_url,
        f"/internal/users/{user_id}/groups",
        user_id,
        InternalTokenAuth(token=internal_token),
        refused_status=404,
    )
