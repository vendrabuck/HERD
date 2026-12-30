"""Versioned v1 reservation facade.

A thin, stable external API that forwards the caller's JWT to the internal
reservations service. RBAC and device-group visibility are enforced unchanged by
the downstream service; this facade only validates that a JWT is present and valid,
freezes the v1 request/response contract, and propagates upstream status codes.

The app is mounted under /api/v1 by Traefik (which strips the prefix), so these
routes carry no extra prefix and the app sees /reservations.
"""

import logging
import uuid
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from herd_common.auth import make_auth_dependencies
from herd_common.internal_client import ForwardedAuth, call_service
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    read_json_body,
    read_relayed_body,
)
from pydantic import ValidationError

from app.config import settings
from app.schemas.reservation import (
    V1ReservationList,
    V1ReservationRequest,
    V1ReservationResponse,
)

logger = logging.getLogger(__name__)

get_current_user_payload, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(tags=["v1-reservations"])
bearer_scheme = HTTPBearer()

# The one failure of a facade route whose upstream cannot be used: unreachable, too
# slow, or a 2xx whose body is not the documented shape (INTEG-FACADE-14, -16).
UNAVAILABLE_DETAIL = "Reservations service unavailable"

# The detail of a relayed non-2xx whose body cannot be answered again (INTEG-FACADE-13).
UPSTREAM_ERROR_DETAIL = "Upstream error"

# The fields `_to_v1` needs in a reservation, and those of them that are times. A time
# must be an ISO 8601 time with an offset, as reservations renders its timezone-aware
# columns: the v1 model would read a JSON number, or a string of digits, as a Unix
# time, and a date alone or a time without an offset as a naive datetime.
_REQUIRED_FIELDS = ("id", "status", "device_ids", "start_time", "end_time", "created_at")
_TIME_FIELDS = ("start_time", "end_time", "created_at")


async def _forward(
    method: str,
    path: str,
    *,
    token: str,
    json: Any | None = None,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    """Forward a request to the reservations service, carrying the caller's JWT.

    Forwarding the bearer token (rather than an internal token) is what lets the
    downstream service enforce RBAC and device-group visibility as the real user.
    On a transport failure (upstream unreachable, timed out, or no pooled
    connection free within the timeout), raise 503. The timeout is
    RESERVATIONS_TIMEOUT_SECONDS, short because the facade is a synchronous hop in
    front of reservations: a slow upstream surfaces as a 503 rather than hanging
    the external caller.
    """
    try:
        return await call_service(
            settings.reservations_service_url,
            method,
            path,
            json_body=json,
            params=params,
            timeout=settings.reservations_timeout_seconds,
            auth=ForwardedAuth(authorization=f"Bearer {token}"),
        )
    except httpx.RequestError:
        logger.warning("reservations service unreachable for %s %s", method, path)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)


def _unusable(method: str, path: str, exc: UpstreamBodyUnusable) -> HTTPException:
    """The 503 for a 2xx whose body the facade cannot use (issue #2023).

    Logged by the helper's fixed `reason` code, never the body or `resp.text`; the
    answer is the same fixed detail as an unreachable upstream, so nothing reservations
    sent reaches the external caller.
    """
    logger.warning(
        "reservations answered an unusable body for %s %s (%s)",
        method,
        path,
        exc.reason,
        extra={"action": "v1_reservations_body_unusable", "reason": exc.reason},
    )
    return HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)


def _propagate_if_error(resp: httpx.Response) -> None:
    """Re-raise an upstream non-2xx as the same status code to the external caller.

    A 403/404/409/422 from reservations becomes the same to the v1 client, so the
    facade is transparent for error semantics. The detail is taken from the upstream
    JSON `detail` when present, else the whole JSON body. A body that is not JSON, or
    that this service could not render again (nested deeper than
    `JSON_OBJECT_MAX_DEPTH` levels, a lone surrogate, a non-finite number; issue #2033),
    keeps the status with the fixed `UPSTREAM_ERROR_DETAIL`, never the body's text, and
    is logged by the helper's fixed reason.
    """
    if resp.is_success:
        return
    detail: Any
    try:
        body = read_relayed_body(resp)
        detail = body.get("detail", body) if isinstance(body, dict) else body
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "reservations answered HTTP %s with a body that could not be relayed (%s)",
            resp.status_code,
            exc.reason,
            extra={"action": "v1_reservations_error_body_unusable", "reason": exc.reason},
        )
        detail = UPSTREAM_ERROR_DETAIL
    raise HTTPException(status_code=resp.status_code, detail=detail)


def _is_offset_time(value: object) -> bool:
    """True when `value` is a string `datetime.fromisoformat` reads as an ISO 8601
    time with an offset (`Z` included)."""
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _usable_reservation(data: object) -> bool:
    """True when `data` is an object holding every field `_to_v1` needs, its three
    times as ISO 8601 times with an offset. Every other type check is the v1 model's,
    which takes a JSON string and nothing else for an id, a device id, `status`, or
    `purpose_category`, and an array for `device_ids`."""
    return (
        isinstance(data, dict)
        and all(key in data for key in _REQUIRED_FIELDS)
        and all(_is_offset_time(data[key]) for key in _TIME_FIELDS)
    )


def _to_v1(data: object) -> V1ReservationResponse:
    """Translate an internal reservation payload into the frozen v1 view.

    Raises `UpstreamBodyUnusable` (`wrong_field`) when a field it needs is missing,
    a time is not an ISO 8601 time with an offset, or the v1 model refuses a value
    (an id that is not a UUID string, a `status` that is not a string): never a
    KeyError or a pydantic error, each of which answered 500 before issue #2023.
    The model's error is dropped before the raise, since it quotes the value it
    refused.
    """
    if not _usable_reservation(data):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    view: V1ReservationResponse | None = None
    try:
        view = V1ReservationResponse(
            id=data["id"],
            status=data["status"],
            device_ids=data["device_ids"],
            topology_id=data.get("topology_id"),
            start_time=data["start_time"],
            end_time=data["end_time"],
            created_at=data["created_at"],
            purpose_category=data.get("purpose_category"),
        )
    except ValidationError:
        pass
    # Raised outside the except block, so the refused value is not its context.
    if view is None:
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return view


def _v1_list(data: dict[str, Any], skip: int, limit: int) -> V1ReservationList:
    """The v1 list from reservations' list answer (INTEG-FACADE-7, -16).

    `items` must be an array of usable reservations. `total`, `skip`, and `limit`
    each fall back (to 0 and the caller's own `skip` and `limit`) only when the key
    is absent; a present one is used only when it is a JSON integer at or above 0
    (`is_page_total`, issue #1990), so a boolean, a string, a float, a negative
    number, or null is `wrong_field`, never a count pydantic coerced.
    """
    items = data.get("items")
    if not isinstance(items, list):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    paging = {}
    for key, fallback in (("total", 0), ("skip", skip), ("limit", limit)):
        value = data.get(key, fallback)
        if not is_page_total(value):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        paging[key] = value
    return V1ReservationList(items=[_to_v1(item) for item in items], **paging)


@router.post(
    "/reservations",
    response_model=V1ReservationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_reservation(
    body: V1ReservationRequest,
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Reserve devices. Forwards the translated body to reservations as the caller."""
    upstream_body = {
        "device_ids": [str(d) for d in body.device_ids],
        "start_time": body.start_time.isoformat(),
        "end_time": body.end_time.isoformat(),
        "purpose": body.purpose,
        "topology_id": str(body.topology_id) if body.topology_id else None,
        "topology_revision": body.topology_revision,
        "purpose_category": body.purpose_category,
    }
    resp = await _forward("POST", "/", token=credentials.credentials, json=upstream_body)
    _propagate_if_error(resp)
    try:
        return _to_v1(read_json_body(resp, expect=dict))
    except UpstreamBodyUnusable as exc:
        raise _unusable("POST", "/", exc) from None


@router.get("/reservations", response_model=V1ReservationList)
async def list_reservations(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """List the caller's reservations (visibility enforced downstream)."""
    resp = await _forward(
        "GET",
        "/",
        token=credentials.credentials,
        params={"skip": skip, "limit": limit},
    )
    _propagate_if_error(resp)
    try:
        return _v1_list(read_json_body(resp, expect=dict), skip, limit)
    except UpstreamBodyUnusable as exc:
        raise _unusable("GET", "/", exc) from None


@router.get("/reservations/{reservation_id}", response_model=V1ReservationResponse)
async def get_reservation(
    reservation_id: uuid.UUID,
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Fetch one reservation's status (ownership/visibility enforced downstream)."""
    path = f"/{reservation_id}"
    resp = await _forward("GET", path, token=credentials.credentials)
    _propagate_if_error(resp)
    try:
        return _to_v1(read_json_body(resp, expect=dict))
    except UpstreamBodyUnusable as exc:
        raise _unusable("GET", path, exc) from None


@router.delete("/reservations/{reservation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_reservation(
    reservation_id: uuid.UUID,
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Cancel a reservation."""
    resp = await _forward("DELETE", f"/{reservation_id}", token=credentials.credentials)
    _propagate_if_error(resp)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/reservations/{reservation_id}/release", response_model=V1ReservationResponse)
async def release_reservation(
    reservation_id: uuid.UUID,
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Release a reservation early (frees its devices before the scheduled end)."""
    path = f"/{reservation_id}/release"
    resp = await _forward("PUT", path, token=credentials.credentials)
    _propagate_if_error(resp)
    try:
        return _to_v1(read_json_body(resp, expect=dict))
    except UpstreamBodyUnusable as exc:
        raise _unusable("PUT", path, exc) from None


@router.get("/reservations/{reservation_id}/wiring-status")
async def get_reservation_wiring_status(
    reservation_id: uuid.UUID,
    _payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Read a reservation's layered per-connection wiring status (ADR 0009 phase 8).

    Read-only passthrough to the reservations service's owner-or-admin gated
    wiring-status proxy: ownership and visibility are enforced downstream as the real
    caller, exactly like the other facade endpoints. The payload is relayed verbatim
    rather than frozen into a v1 model: its shape is owned by the wiring-status
    surface (rows tagged `layer` "l1"/"l2"/"l3" plus the reservation-level
    last_applied_fork_version and frozen markers, documented in docs/EXTERNAL_API.md)
    and evolves additively there, so freezing a copy here would only drift. The
    manual retry channel is deliberately NOT exposed through the facade: retry is an
    operational action scoped to the interactive UI and internal surface. The shape
    it checks is the top level and the depth: a 2xx whose body is not a JSON object,
    or nests deeper than `JSON_OBJECT_MAX_DEPTH` levels, answers the facade's 503
    (INTEG-FACADE-16). The depth bound is checked here because the body is answered
    whole, and FastAPI's encoder recurses: a body a few hundred levels short of the
    decoder's own limit would otherwise answer 500. Execution's honest answer nests
    three levels (the object, `connections`, each row).
    """
    path = f"/{reservation_id}/wiring-status"
    resp = await _forward("GET", path, token=credentials.credentials)
    _propagate_if_error(resp)
    try:
        return read_relayed_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        raise _unusable("GET", path, exc) from None
