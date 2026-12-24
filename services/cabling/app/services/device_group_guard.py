import logging
import uuid

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings

logger = logging.getLogger(__name__)


class DeviceNotFoundError(Exception):
    """Raised when inventory confirms the device does not exist (404).

    Distinct from the None-returning path below, which covers transport
    failures and non-404 error responses: those are genuine "could not verify"
    cases, while a 404 is inventory affirmatively saying the device is gone.
    See issue #392.
    """

    def __init__(self, device_id: uuid.UUID):
        self.device_id = device_id
        super().__init__(f"Device {device_id} not found")


class DeviceGroupsUnreadableError(Exception):
    """Raised when inventory answered with a body that cannot be used.

    Its text is the reader's fixed reason, never anything of the body. Both creates
    answer 503 and create nothing (TOPO-BOUND-3, TOPO-BOUND-4).
    """


async def fetch_device_group_ids(device_id: uuid.UUID, bearer_token: str) -> set[str] | None:
    """Return the set of device-group ids the device belongs to.

    An empty set means the device is in no group. None means membership could
    not be determined: inventory unreachable or a non-404 error. Raises
    DeviceGroupsUnreadableError for a body that is not a list of objects each with
    a UUID `id`. A single create treats None as fail-open so an inventory hiccup
    does not block admin cabling (TOPO-BOUND-3); a bulk create refuses the batch
    (TOPO-BOUND-4). Raises DeviceNotFoundError on a 404, so callers can
    distinguish "device confirmed gone" from "could not verify" instead of
    fail-open on both.

    Reuses inventory's existing JWT endpoint by forwarding the caller's token,
    mirroring the cross-service pattern in reservation_guard.py.
    """
    url = f"{settings.inventory_service_url.rstrip('/')}/device-groups/device/{device_id}"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 404:
                raise DeviceNotFoundError(device_id)
            if resp.status_code >= 400:
                logger.warning(
                    "device_group_guard_bad_response",
                    extra={"status": resp.status_code, "device_id": str(device_id)},
                )
                return None
            groups = read_json_body(resp, expect=list)
            if not all(isinstance(g, dict) and is_uuid_text(g.get("id")) for g in groups):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            return {group["id"] for group in groups}
    except DeviceNotFoundError:
        raise
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "device_group_guard_bad_body",
            extra={"device_id": str(device_id), "reason": exc.reason},
        )
        raise DeviceGroupsUnreadableError(exc.reason) from None
    except Exception as exc:
        # The detail and the log carry the class name; a failure that is not the
        # call's own also logs its traceback.
        logger.warning(
            "device_group_guard_unreachable",
            extra={"device_id": str(device_id), "error": type(exc).__name__},
            exc_info=None if isinstance(exc, httpx.HTTPError) else exc,
        )
        return None
