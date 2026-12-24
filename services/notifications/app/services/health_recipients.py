"""Recipient resolver for device.health_transition events.

The notifications service fans out a health-transition notification to
admins (cached) + users with an active reservation on the affected
device (not cached: cheap per-device lookup, churns frequently).

Failures on either side log a warning and return what was successfully
fetched. If both fetches fail the resolver returns an empty list and the
dispatch silently produces zero messages; matches the closed-default
posture used elsewhere when an upstream service is unreachable.
"""

import logging
import uuid

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.ttl_cache import SingletonTTLCache, Uncached
from herd_common.upstream_body import UpstreamBodyUnusable, is_uuid_text, read_json_body

from app.config import settings

logger = logging.getLogger(__name__)

# Seconds each lookup may take, per phase; kept at their own values (issue #1346:
# only the calls that took 10 seconds read an upstream timeout setting).
ADMIN_LIST_TIMEOUT_SECONDS = 5.0
HOLDERS_FETCH_TIMEOUT_SECONDS = 5.0


def _user_ids(resp: httpx.Response) -> list[uuid.UUID]:
    """The user ids of a 200 answer that is a list, in its order; an entry that is not a
    UUID string is skipped, so one bad entry does not cost the others their message.
    Raises `UpstreamBodyUnusable` for a body that is not a list."""
    return [uuid.UUID(i) for i in read_json_body(resp, expect=list) if is_uuid_text(i)]


class AdminListClient:
    """TTL-cached fetcher for the list of admin user-ids.

    Admin list rarely changes so a single in-process cache is fine. TTL
    is bounded by `settings.health_notify_admin_cache_ttl_seconds`.
    Mirror of `preferences_client.PreferencesClient` cache shape, but
    keyed on a singleton (the list is global, not per-user).
    """

    def __init__(
        self,
        base_url: str | None = None,
        internal_token: str | None = None,
        ttl_seconds: int | None = None,
    ):
        self._base_url = (base_url or settings.auth_service_url).rstrip("/")
        self._token = internal_token if internal_token is not None else settings.internal_api_token
        self._ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else settings.health_notify_admin_cache_ttl_seconds
        )
        self._cache: SingletonTTLCache[list[uuid.UUID]] = SingletonTTLCache(
            fetch=self._fetch, ttl_seconds=self._ttl
        )

    async def list_admins(self) -> list[uuid.UUID]:
        return list(await self._cache.get())

    async def _fetch(self) -> list[uuid.UUID] | Uncached[list[uuid.UUID]]:
        """Fetch the admin ids; a failure returns `Uncached([])` (issue #1075).

        The empty fallback covers the event that hit the failure; marking it
        Uncached keeps it out of the cache so the next event asks auth again.
        A 200 with an empty list is an answer and is cached.
        """
        if not self._token:
            logger.warning(
                "health_recipients: INTERNAL_API_TOKEN unset; cannot fetch admin list",
                extra={"action": "admin_fetch_no_token"},
            )
            return Uncached([])
        try:
            resp = await call_service(
                self._base_url,
                "GET",
                "/internal/admins",
                timeout=ADMIN_LIST_TIMEOUT_SECONDS,
                auth=InternalTokenAuth(token=self._token),
            )
        except httpx.HTTPError:
            logger.warning(
                "Failed to fetch admin list from auth; returning empty",
                extra={"action": "admin_fetch_failed"},
                exc_info=True,
            )
            return Uncached([])
        if resp.status_code != 200:
            logger.warning(
                "Non-200 from auth /internal/admins; returning empty",
                extra={"action": "admin_fetch_non_200", "status": resp.status_code},
            )
            return Uncached([])
        try:
            return _user_ids(resp)
        except UpstreamBodyUnusable as exc:
            logger.warning(
                "auth /internal/admins returned an unusable body",
                extra={"action": "admin_fetch_malformed", "reason": exc.reason},
            )
            return Uncached([])

    def invalidate(self) -> None:
        self._cache.invalidate()


async def _fetch_active_reservation_holders(device_id: uuid.UUID) -> list[uuid.UUID]:
    """Return user_ids of every active reservation on this device.

    Per-device lookup: not cached, but cheap (single ACTIVE-status DB
    scan filtered to the device).
    """
    if not settings.internal_api_token:
        logger.warning(
            "health_recipients: INTERNAL_API_TOKEN unset; cannot fetch reservation holders",
            extra={"action": "holders_fetch_no_token"},
        )
        return []
    try:
        resp = await call_service(
            settings.reservations_service_url.rstrip("/"),
            "GET",
            "/internal/active-users",
            params={"device_id": str(device_id)},
            timeout=HOLDERS_FETCH_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except httpx.HTTPError:
        logger.warning(
            "Failed to fetch reservation holders from reservations; returning empty",
            extra={"action": "holders_fetch_failed", "device_id": str(device_id)},
            exc_info=True,
        )
        return []
    if resp.status_code != 200:
        logger.warning(
            "Non-200 from reservations /internal/active-users; returning empty",
            extra={
                "action": "holders_fetch_non_200",
                "device_id": str(device_id),
                "status": resp.status_code,
            },
        )
        return []
    try:
        return _user_ids(resp)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "reservations /internal/active-users returned an unusable body",
            extra={
                "action": "holders_fetch_malformed",
                "device_id": str(device_id),
                "reason": exc.reason,
            },
        )
        return []


_admin_client: AdminListClient | None = None


def get_admin_client() -> AdminListClient:
    global _admin_client
    if _admin_client is None:
        _admin_client = AdminListClient()
    return _admin_client


def set_admin_client(client: AdminListClient | None) -> None:
    """Test seam: swap the module-level singleton (e.g. for fakes)."""
    global _admin_client
    _admin_client = client


async def resolve_health_recipients(device_id: uuid.UUID) -> list[uuid.UUID]:
    """Deduped union of admin user-ids and active reservation holders."""
    admins = await get_admin_client().list_admins()
    holders = await _fetch_active_reservation_holders(device_id)
    seen: set[uuid.UUID] = set()
    out: list[uuid.UUID] = []
    for uid in (*admins, *holders):
        if uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return out
