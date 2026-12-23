"""Resolve a device's driver-published config schema by proxying execution.

The execution service captures each driver's config_schema() once per SHA256
(issue #23). Inventory asks for it over the internal-token endpoint and uses it
to validate config-version writes, falling back to the hardcoded registry in
herd_common.device_config when the driver published nothing or execution is
unreachable.

Design choices (see docs/design/0002-driver-published-config-schemas.md):
  - No second persistent cache. Execution already caches by SHA256. We add only
    a tiny in-process TTL memo keyed by (driver_id, sha256) to coalesce bursts;
    the key includes the SHA256 so replacing a driver file can never serve a
    stale schema. The memo holds at most _MEMO_MAX_ENTRIES answers: each store
    drops the expired ones, then the oldest while it is full.
  - A schema past a published schema's structural bounds
    (herd_common.device_config.published_schema_text) is refused where it is
    received: one WARNING with the bound's fixed text, and None (the registry).
  - Fail-open. Any error (execution down, non-2xx, malformed payload) returns
    None so the caller degrades to the registry rather than 503-ing a config
    write.
"""

from __future__ import annotations

import logging
import time

import httpx
from herd_common.device_config import published_schema_text
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings
from app.models.device import Device
from app.models.driver_package import DriverPackage

logger = logging.getLogger(__name__)

# Short in-process memo: {(driver_id, sha256): (expires_at, schema_or_None)}.
# Keyed by SHA256 so a driver-file replace invalidates implicitly.
_MEMO: dict[tuple[str, str], tuple[float, dict | None]] = {}
_MEMO_TTL_SECONDS = 30.0
_MEMO_MAX_ENTRIES = 256


def _remember(key: tuple[str, str], now: float, schema: dict | None) -> None:
    """Store an answer: drop the expired ones, then the oldest while the memo is
    full, so it never holds more than _MEMO_MAX_ENTRIES answers."""
    _MEMO.pop(key, None)
    for stale in [k for k, (expires_at, _) in _MEMO.items() if expires_at <= now]:
        del _MEMO[stale]
    while len(_MEMO) >= _MEMO_MAX_ENTRIES:
        del _MEMO[next(iter(_MEMO))]
    _MEMO[key] = (now + _MEMO_TTL_SECONDS, schema)


def driver_for_device(device: Device) -> DriverPackage | None:
    """Resolve a device's driver package, or None if unresolvable.

    Both `device.template` and `template.driver` are eager (`lazy="joined"`)
    relationships (see app/models/device.py and app/models/template.py), so
    this is a plain attribute walk with no extra query. Public because
    manage_guard and apply_scheduler share this lookup (issue #839); do not
    add a second copy.
    """
    template = device.template
    return template.driver if template else None


async def _fetch_published_schema(driver: DriverPackage) -> dict | None:
    """Proxy execution's /drivers/{id}/config-schema. Returns the schema or None.

    None means "no published schema; use the registry", which also covers every
    failure mode (network error, non-2xx, malformed payload, has_schema=False).
    """
    cache_key = (str(driver.id), driver.sha256)
    now = time.monotonic()
    memo = _MEMO.get(cache_key)
    if memo is not None and memo[0] > now:
        return memo[1]

    url = f"{settings.execution_service_url.rstrip('/')}/drivers/{driver.id}/config-schema"
    params = {
        "sha256": driver.sha256,
        "filename": driver.filename,
        "connection_type": driver.connection_type,
    }
    headers = {"X-Internal-Token": settings.internal_api_token}
    schema: dict | None = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params, headers=headers)
        if resp.status_code == 200:
            # An unusable body means the registry (fail open, issues #1096, #2032).
            body = read_json_body(resp, expect=dict)
            has_schema = body.get("has_schema")
            if not isinstance(has_schema, bool):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            if has_schema:
                schema = body.get("schema")
                if not isinstance(schema, dict):
                    raise UpstreamBodyUnusable(WRONG_FIELD)
                _, problem = published_schema_text(schema)
                if problem is not None:
                    logger.warning(
                        "published schema for driver %s is past a published schema's "
                        "bounds (%s); using registry",
                        driver.id,
                        problem,
                    )
                    schema = None
        else:
            logger.warning(
                "execution config-schema returned %s for driver %s; using registry",
                resp.status_code,
                driver.id,
            )
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        # Fail-open: a transient execution outage must not block config authoring.
        logger.warning(
            "could not resolve published schema for driver %s (%s); using registry",
            driver.id,
            exc.reason if isinstance(exc, UpstreamBodyUnusable) else type(exc).__name__,
        )
        schema = None

    _remember(cache_key, now, schema)
    return schema


async def published_schema_for_device(device: Device) -> dict | None:
    """Return the device driver's published config schema, or None for fallback.

    None signals the caller to validate against the hardcoded registry. This is
    the single resolution point shared by the create/restore write paths and the
    admin-readable proxy route.
    """
    driver = driver_for_device(device)
    if driver is None:
        return None
    return await _fetch_published_schema(driver)


async def published_schema_for_driver(driver: DriverPackage) -> dict | None:
    """Return a driver package's published config schema, or None for fallback."""
    return await _fetch_published_schema(driver)


def _invalidate_memo() -> None:
    """Test hook: clear the in-process memo."""
    _MEMO.clear()
