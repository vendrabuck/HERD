"""Cross-service ACL helpers.

`user_has_manage_or_owns_active_reservation` consolidates the duplicated
`_user_has_acl_manage` helper that lived in three places (inventory's
device_configs and apply_jobs routers, execution's executions router) and
adds the reservation-owner free pass: a caller who owns a currently-active
reservation containing the device satisfies `manage` for the purposes of
config-version writes and apply-job scheduling.

Closed-by-default: any failure path (network error, non-2xx, malformed
JSON, missing token) returns False so the caller cannot accidentally
authorize a request.
"""

from __future__ import annotations

import logging

import httpx

from herd_common.internal_client import ForwardedAuth, InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

logger = logging.getLogger(__name__)

_ACL_HTTP_TIMEOUT_SECONDS = 5.0


def _json_flag(resp: httpx.Response, key: str) -> bool:
    """The JSON boolean under `key` of a 200 answer's object, closed by default.

    A body `read_json_body` refuses, or one whose `key` is missing or not a JSON
    boolean, is an unusable answer and counts as no, like any other failure path
    (issues #1096, #2032); it never raises. The log line holds the fixed reason.
    """
    try:
        flag = read_json_body(resp, expect=dict).get(key)
        if not isinstance(flag, bool):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.info("acl_answer_unusable", extra={"flag": key, "reason": exc.reason})
        return False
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
    resource type). Closed-by-default: network error, non-200, or malformed
    JSON returns False.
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
    return _json_flag(resp, "allowed")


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
) -> bool:
    """Ask reservations service whether the user owns an active reservation
    containing this device.

    Uses INTERNAL_API_TOKEN auth (not the caller's JWT) because reservations'
    /internal/active endpoint is the service-to-service surface. The caller
    is identified by the user_id query parameter, not by the bearer token.
    """
    if not internal_api_token:
        return False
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
        return False
    if resp.status_code != 200:
        return False
    return _json_flag(resp, "owns_active")


async def _explicit_acl_manage_internal(
    user_id: str,
    device_id: str,
    acl_service_url: str,
    internal_api_token: str,
) -> bool:
    """Ask the ACL service's internal-token route (POST /internal/check)
    whether the user has an explicit `manage` grant, for a caller with no
    user JWT to forward.
    """
    if not internal_api_token:
        return False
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
        return False
    if resp.status_code != 200:
        return False
    return _json_flag(resp, "allowed")


async def user_has_manage_internal(
    *,
    user_id: str,
    device_id: str,
    acl_service_url: str,
    internal_api_token: str,
) -> bool:
    """True iff the user has an explicit `manage` ACL grant on this device,
    resolved with no user JWT (issue #704).

    Used at fire time by a scheduled job re-checking its creator's
    authority: the scheduler holds only the job's created_by user_id, not a
    bearer token, so the JWT-guarded user_has_grant/POST /check path is not
    available. Closed-by-default on any failure (see
    _explicit_acl_manage_internal).
    """
    return await _explicit_acl_manage_internal(
        str(user_id), str(device_id), acl_service_url, internal_api_token
    )


async def user_has_manage_or_owns_active_reservation_internal(
    *,
    user_id: str,
    device_id: str,
    acl_service_url: str,
    reservations_service_url: str,
    internal_api_token: str,
) -> bool:
    """Internal-token counterpart of user_has_manage_or_owns_active_reservation
    (issue #704), for a caller with no user JWT to forward.

    True iff the user has an explicit `manage` grant (via ACL's
    POST /internal/check) OR owns an ACTIVE reservation containing the
    device (via reservations' existing GET /internal/active, unchanged).
    Both checks run under INTERNAL_API_TOKEN. Closed-by-default: any
    failure on either leg is treated as "no", not propagated.
    """
    user_id_str = str(user_id)
    device_id_str = str(device_id)
    if await user_has_manage_internal(
        user_id=user_id_str,
        device_id=device_id_str,
        acl_service_url=acl_service_url,
        internal_api_token=internal_api_token,
    ):
        return True
    return await _owns_active_reservation(
        user_id_str,
        device_id_str,
        reservations_service_url,
        internal_api_token,
    )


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
    return await _owns_active_reservation(
        user_id_str,
        device_id_str,
        reservations_service_url,
        internal_api_token,
    )
