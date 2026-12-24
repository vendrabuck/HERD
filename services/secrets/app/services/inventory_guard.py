"""Cross-service guard: does a hypervisor still reference a secret?

Issue #456: delete_secret had no reference guard, unlike inventory's
delete_hypervisor and delete_driver (both 409 while templates reference
them), so an admin could delete a secret a hypervisor still referenced. The
dangle is not cosmetic: execution's dynamic provisioning treats a missing
secret as a PermanentEventError, so every later reservation against that
hypervisor's templates fails at provision time, far from the cause.

This is the first inbound reference INTO secrets from another service's
schema, so it mirrors the shape of inventory's issue #337 reservation guard
(services/inventory/app/services/reservation_guard.py): an internal-token
reverse lookup against the owning service, failing CLOSED with 503 on a
transport error, a non-200, or a 200 it cannot read (issue #1084). A
secret delete is destructive and rare, so an unverifiable reference check
must block, not silently let the delete through. No force flag, per the
issue #391 reasoning: the escape hatch is re-pointing or deleting the
referencing hypervisor first, which is the correct order anyway.

Known and accepted TOCTOU window, the same class #337 accepted: a
hypervisor registering (which validates the secret exists) concurrently
with a delete whose reverse lookup ran first can still produce a dangle;
both sides are rare admin actions and the UI renders the orphaned state.

If a second service ever grows a reference to secrets, the fan-out here is
the signal to migrate to a claims registry local to this service (the
option C shape in the #456 decision writeup); the 409 contract stays the
same either way. Issue #1650 met that condition for the integration service's
webhook signing keys with a narrower shape: the row records the service that
manages it (`managed_by`, app/services/managed.py), the admin routes refuse a
managed row, and inventory refuses one as a hypervisor credential. The internal
delete of a managed row still runs this check, for a hypervisor that was pointed
at the key before the column existed.
"""

import logging
import uuid

import httpx
from fastapi import HTTPException
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings

logger = logging.getLogger(__name__)

UPSTREAM_ERROR_DETAIL = "inventory service returned an error while checking secret references"
# Seconds the reverse lookup may take, per phase; kept at its own value rather than
# a setting (issue #1346: only the calls that took 10 seconds read one).
INVENTORY_TIMEOUT_SECONDS = 5.0


async def find_hypervisors_referencing_secret(secret_id: uuid.UUID) -> list[dict]:
    """Return [{id, name}, ...] for hypervisors referencing this secret.

    Calls inventory's by-secret internal endpoint with X-Internal-Token.
    Raises HTTPException(503) on a transport error, a non-200 response, or a
    200 whose body is not a JSON list of objects each with a UUID `id` and a
    string `name`, instead of failing open; see the module docstring for why.
    With INTERNAL_API_TOKEN unset it raises the non-200 answer's 503 without
    calling inventory, whose internal route refuses an empty token.
    """
    if not settings.internal_api_token:
        # Every internal route refuses an empty token (403), which this guard
        # answers with its 503 below; call_service refuses to send one at all.
        logger.error("INTERNAL_API_TOKEN unset while checking secret references")
        raise HTTPException(status_code=503, detail=UPSTREAM_ERROR_DETAIL)
    try:
        resp = await call_service(
            settings.inventory_service_url.rstrip("/"),
            "GET",
            f"/hypervisors/by-secret/{secret_id}/internal",
            timeout=INVENTORY_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except httpx.HTTPError as exc:
        logger.error(
            "inventory service unreachable while checking secret references: %s",
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="inventory service unreachable while checking secret references",
        ) from exc

    if resp.status_code != 200:
        logger.error(
            "inventory service returned %s while checking secret references",
            resp.status_code,
        )
        raise HTTPException(status_code=503, detail=UPSTREAM_ERROR_DETAIL)

    # Issues #1084 and #2256: a 200 whose body is not the documented list is as
    # unverifiable as a 5xx (the rule inventory follows for reservations'
    # answers, issue #1019), so it fails closed with the same 503.
    try:
        body = read_json_body(resp, expect=list)
        if not all(_is_reference(item) for item in body):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.error(
            "inventory service answered 200 with an unusable body while checking "
            "secret references (%s)",
            exc.reason,
        )
        raise HTTPException(status_code=503, detail=UPSTREAM_ERROR_DETAIL) from None
    return body


def _is_reference(item: object) -> bool:
    """Whether `item` is an object with the two fields the 409 names a hypervisor by."""
    return (
        isinstance(item, dict)
        and is_uuid_text(item.get("id"))
        and isinstance(item.get("name"), str)
    )


def secret_in_use_http(referencing: list[dict]) -> HTTPException:
    """The 409 a delete answers while hypervisors reference the secret
    (OPS-SECRET-13), naming them so the fix is actionable."""
    return HTTPException(
        status_code=409,
        detail={
            "error": "secret_in_use",
            "hypervisor_ids": [str(h.get("id")) for h in referencing],
            "hypervisor_names": [str(h.get("name")) for h in referencing],
        },
    )
