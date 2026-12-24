"""Cross-service ACL helpers.

`user_has_manage_or_owns_active_reservation` consolidates the duplicated
`_user_has_acl_manage` helper that lived in three places (inventory's
device_configs and apply_jobs routers, execution's executions router) and
adds the reservation-owner free pass: a caller who owns a currently-active
reservation containing the device satisfies `manage` for the purposes of
config-version writes and apply-job scheduling.

Each question to a peer has three answers: yes, no, and not known (a network
error, a status other than 200, an unusable body, a missing token). Each leg
below returns `True`, `False`, or `None` for them, so there is one reading of
each peer answer, and what a caller does with "not known" depends on whether
it can ask again:

- `user_has_grant` and `user_has_manage_or_owns_active_reservation` serve a
  request that must be answered now. They are closed by default: "not known"
  is False, so a failure never authorizes a request.
- `user_has_manage_or_owns_active_reservation_internal` serves a background job
  that can ask again. It raises `AuthorityNotKnown` (issue #2254), so "nobody
  answered" is never taken for "not authorized", nor for a yes.

The job's creator is not there to present a token, so the background variant
first asks auth whether the account is active, and says yes only for an active one.
"""

from __future__ import annotations

import logging

import httpx

from herd_common.internal_client import ForwardedAuth, InternalTokenAuth, call_service
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

logger = logging.getLogger(__name__)

_ACL_HTTP_TIMEOUT_SECONDS = 5.0


class AuthorityNotKnown(Exception):
    """Neither yes nor no: a peer that decides the question did not answer it."""


def _json_flag(resp: httpx.Response, key: str) -> bool | None:
    """The JSON boolean under `key` of a 200 answer's object, or None.

    A body `read_json_body` refuses, or one whose `key` is missing or not a JSON
    boolean, is an unusable answer and not known, like any other failure path
    (issues #1096, #2032); it never raises. The log line holds the fixed reason.
    """
    try:
        flag = read_json_body(resp, expect=dict).get(key)
        if not isinstance(flag, bool):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.info("acl_answer_unusable", extra={"flag": key, "reason": exc.reason})
        return None
    return flag


async def user_has_grant(
    *,
    user_id: str,
    resource_type: str,
    resource_id: str,
    permission: str,
    authorization: str,
    acl_service_url: str,
) -> bool:
    """Ask the ACL service whether the user has an explicit grant.

    Generic over resource_type/permission (issue #39 added the `secret`
    resource type). Closed-by-default: network error, non-200 (acl's 503 when
    it could not read the user's groups included), or malformed JSON returns
    False.
    """
    body = {
        "user_id": user_id,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "permission": permission,
    }
    try:
        resp = await call_service(
            acl_service_url.rstrip("/"),
            "POST",
            "/check",
            json_body=body,
            timeout=_ACL_HTTP_TIMEOUT_SECONDS,
            auth=ForwardedAuth(authorization=authorization),
        )
    except httpx.HTTPError as exc:
        logger.info("acl_check_unreachable", extra={"error": str(exc)})
        return False
    if resp.status_code != 200:
        return False
    return _json_flag(resp, "allowed") is True


async def _explicit_acl_manage(
    user_id: str,
    device_id: str,
    authorization: str,
    acl_service_url: str,
) -> bool:
    """Ask the ACL service whether the user has an explicit `manage` grant."""
    return await user_has_grant(
        user_id=user_id,
        resource_type="device",
        resource_id=device_id,
        permission="manage",
        authorization=authorization,
        acl_service_url=acl_service_url,
    )


async def _owns_active_reservation(
    user_id: str,
    device_id: str,
    reservations_service_url: str,
    internal_api_token: str,
) -> bool | None:
    """Ask reservations service whether the user owns an active reservation
    containing this device; None when it did not answer.

    Uses INTERNAL_API_TOKEN auth (not the caller's JWT) because reservations'
    /internal/active endpoint is the service-to-service surface. The caller
    is identified by the user_id query parameter, not by the bearer token.
    """
    if not internal_api_token:
        return None
    params = {"user_id": user_id, "device_id": device_id}
    try:
        resp = await call_service(
            reservations_service_url.rstrip("/"),
            "GET",
            "/internal/active",
            params=params,
            timeout=_ACL_HTTP_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=internal_api_token),
        )
    except httpx.HTTPError as exc:
        logger.info("reservations_active_unreachable", extra={"error": str(exc)})
        return None
    if resp.status_code != 200:
        return None
    return _json_flag(resp, "owns_active")


async def _explicit_acl_manage_internal(
    user_id: str,
    device_id: str,
    acl_service_url: str,
    internal_api_token: str,
) -> bool | None:
    """Ask the ACL service's internal-token route (POST /internal/check)
    whether the user has an explicit `manage` grant, for a caller with no
    user JWT to forward; None when it did not answer (its 503 when auth did
    not tell it the user's groups included).
    """
    if not internal_api_token:
        return None
    body = {
        "user_id": user_id,
        "resource_type": "device",
        "resource_id": device_id,
        "permission": "manage",
    }
    try:
        resp = await call_service(
            acl_service_url.rstrip("/"),
            "POST",
            "/internal/check",
            json_body=body,
            timeout=_ACL_HTTP_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=internal_api_token),
        )
    except httpx.HTTPError as exc:
        logger.info("acl_check_internal_unreachable", extra={"error": str(exc)})
        return None
    if resp.status_code != 200:
        return None
    return _json_flag(resp, "allowed")


async def _account_is_active(
    user_id: str,
    auth_service_url: str,
    internal_api_token: str,
) -> bool | None:
    """Ask the auth service whether the account is active now; None when it did
    not answer.

    Reads `GET /internal/users/{user_id}/groups`, the route acl reads an absent
    user's groups from: 200 with a list of groups, possibly empty, for an active
    account, and 404 for one that is inactive or does not exist. Any other
    status, or a 200 whose body is not such a list, is not an answer, the
    reading acl gives it, and is logged by its status or a fixed reason.
    """
    if not internal_api_token:
        return None
    try:
        resp = await call_service(
            auth_service_url.rstrip("/"),
            "GET",
            f"/internal/users/{user_id}/groups",
            timeout=_ACL_HTTP_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=internal_api_token),
        )
    except httpx.HTTPError as exc:
        logger.info("account_state_unreachable", extra={"error": type(exc).__name__})
        return None
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        logger.info("account_state_unusable", extra={"reason": f"status {resp.status_code}"})
        return None
    try:
        rows = read_json_body(resp, expect=list)
        if not all(isinstance(row, dict) and is_uuid_text(row.get("id")) for row in rows):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.info("account_state_unusable", extra={"reason": exc.reason})
        return None
    return True


async def user_has_manage_or_owns_active_reservation_internal(
    *,
    user_id: str,
    device_id: str,
    auth_service_url: str,
    acl_service_url: str,
    reservations_service_url: str,
    internal_api_token: str,
) -> bool:
    """Internal-token counterpart of user_has_manage_or_owns_active_reservation
    (issue #704), for a background job with no user JWT to forward: a scheduled
    job re-checking its creator's authority holds only the job's created_by.

    True when the account is active (`_account_is_active`) and the user has one
    of two grounds: an explicit `manage` grant (ACL's POST /internal/check), or
    an ACTIVE reservation of their own containing the device (reservations' GET
    /internal/active).

    The account comes first. Not active is False, and nobody else is asked. When
    auth did not say, this raises `AuthorityNotKnown` (issue #2254) without
    asking further, since no other answer could be a yes.

    For an active account, a yes on either leg decides whatever the other did,
    False needs a no from both, and without a yes one unanswered leg leaves the
    question open: `AuthorityNotKnown`.
    """
    user_id_str = str(user_id)
    device_id_str = str(device_id)
    active = await _account_is_active(user_id_str, auth_service_url, internal_api_token)
    if active is None:
        raise AuthorityNotKnown
    if not active:
        return False
    granted = await _explicit_acl_manage_internal(
        user_id_str, device_id_str, acl_service_url, internal_api_token
    )
    if granted:
        return True
    owns = await _owns_active_reservation(
        user_id_str, device_id_str, reservations_service_url, internal_api_token
    )
    if owns:
        return True
    if granted is None or owns is None:
        raise AuthorityNotKnown
    return False


async def user_has_manage_or_owns_active_reservation(
    *,
    user_id: str,
    device_id: str,
    authorization: str | None,
    acl_service_url: str,
    reservations_service_url: str,
    internal_api_token: str,
) -> bool:
    """True iff the caller has explicit `manage` ACL on this device OR owns
    an ACTIVE reservation that includes this device.

    The reservation-owner free pass is a deliberate trust trade documented
    in docs/ROLES.md: a reservation owner is treated as effectively
    administrating their own reserved devices for the duration of the
    window. This matches the iter-2 precedent on GET /api/execution/runs.

    Closed-by-default on any error. The bearer token is required for the
    explicit-grant check (it threads through to the ACL service) but not
    for the reservation-owner fallback (that uses INTERNAL_API_TOKEN).
    """
    user_id_str = str(user_id)
    device_id_str = str(device_id)
    if authorization:
        if await _explicit_acl_manage(user_id_str, device_id_str, authorization, acl_service_url):
            return True
    owns = await _owns_active_reservation(
        user_id_str,
        device_id_str,
        reservations_service_url,
        internal_api_token,
    )
    return owns is True
